"""The CAN stream (WebSocket /api/v1/can/buses/{bid}/stream, protocol ser2netweb.can.v1)
against a real server with simulated buses (tests/_can_server.py: "lab" and "peer" share
one simulated bus, so what one sends the other receives).

  * who may open one: a session cookie (viewer up; a page of another site is refused,
    403) or a REST API token (Authorization: Bearer; a wrong one 401, an expired one 401
    with its reason, a personal token acts as its account); none: 401 with the REST API's
    JSON error; an unknown bus 404, a stopped one 409, another subprotocol 400;
  * hello first (protocol, the bus's status, this connection's session id, the role);
    no frames before the first subscribe; subscribe filters ([[can_id, mask], ...], Linux
    matching) and errors; every reply echoes the request's `req`;
  * SEND: a tx event per request (sent with seq / ts, the echo with origin = the session
    when `own`), the peer bus receives it; refusals: a viewer's (not-allowed),
    fd-on-classic-bus, a DLC of 9..15 without cc-len8-dlc (raw-dlc-off), a remote request,
    another user's transmit lock (locked);
  * CONTROL: periodic_add (count, reply job) / periodic_update (other data, the same
    job; an unknown job not_found, a bad frame bad-request) / periodic_remove, lock /
    unlock (the lock events carry the whole list), settings (ok, merged as PUT
    .../settings merges them: a TDC mode alone, CAN FD off; refused for a viewer),
    flush, busrestart, status, a bad op or bad filters;
  * ring replay: subscribe with after_seq sends its reply, then the ring's frames after it,
    then the live ones: every sequence number once, in order, none missing; an after_seq
    past the bus's last frame (a number from before it started anew) says `reset`, sends
    the ring's frames and the live ones (none held back);
  * a slow reader (in process, with a client socket held shut): the frames the server
    could not keep for it are reported as lost where they went missing, and received +
    lost is exactly what the bus carried; one that takes nothing while frames are dropped
    is closed after STALL_S;
  * a bus restart closes the stream (4001, after a closed event); a revoked token closes
    it (4002); a fifth stream of one user on a bus is refused (1013);
  * the ser2netweb-can client package (clients/ser2netweb-can) against this server: it
    finds the bus by name, receives, sends, adds a periodic frame and gives it other
    data, locks, changes a setting and reconnects after a bus restart (a gap event with
    reset: the new run's numbers start from 1).

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_ws.py
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_server import (ADMIN_T, EXPIRED_T, LAB, OFF, OP_T, P_OP, P_VIEW, PEER, VIEW_T, Api,
                         config, running, session_cookie, signed_in, until)
from tests._server import ROOT, Server

from ser2netweb.can import stream
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_RTR_FLAG, F_FD, F_RAW_DLC_SHIFT

sys.path.insert(0, os.path.join(ROOT, "clients", "ser2netweb-can"))


class Stream:
    """A client of the stream: reads messages into `frames` and `events`."""

    def __init__(self, srv: Server, bid: str = LAB, *, token: str | None = None,
                 cookie: str | None = None, origin: str | None = None, query: str = "",
                 subprotocols: tuple = (stream.SUBPROTOCOL,)) -> None:
        from websockets.sync.client import connect

        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if cookie:
            headers["Cookie"] = cookie
        url = f"ws://127.0.0.1:{srv.port}/api/v1/can/buses/{bid}/stream{query}"
        self._connection = connect(url, additional_headers=headers, origin=origin,
                                   subprotocols=list(subprotocols) or None, open_timeout=10,
                                   max_size=stream.MAX_MESSAGE)
        self.ws = self._connection.__enter__()
        self.frames: list = []
        self.events: list[dict] = []
        self.req = 0
        self.closed_code: int | None = None
        self.hello = self.wait(lambda: self.events, 10, "hello")[0]
        assert self.hello["event"] == "hello", self.hello

    def read(self, timeout: float) -> bool:
        """One message (False: none within `timeout`, or the stream is closed)."""
        from websockets.exceptions import ConnectionClosed

        try:
            m = self.ws.recv(timeout=timeout)
        except TimeoutError:
            return False
        except ConnectionClosed as e:
            self.closed_code = e.rcvd.code if e.rcvd is not None else 1006
            return False
        assert isinstance(m, bytes), m
        kind = stream.message_type(m)
        if kind == stream.FRAMES:
            self.frames += stream.decode_frames(m)
        elif kind == stream.EVENT:
            self.events.append(stream.decode_json(m, stream.EVENT))
        elif kind == stream.PONG:
            self.events.append({"event": "pong", "times": stream.decode_pong(m)})
        return True

    def wait(self, predicate, timeout: float = 15.0, what: str = ""):
        end = time.monotonic() + timeout
        while True:
            value = predicate()
            if value:
                return value
            if self.closed_code is not None or time.monotonic() > end:
                raise AssertionError(f"timed out waiting for {what} (closed: "
                                     f"{self.closed_code}); events {self.events[-5:]}")
            self.read(0.2)

    def drain(self, quiet: float = 1.0) -> None:
        while self.read(quiet):
            pass

    def of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e.get("event") == kind]

    def control(self, op: str, **data) -> dict:
        self.req += 1
        req = self.req
        self.ws.send(stream.encode_control(op, req=req, **data))
        return self.wait(lambda: next((e for e in self.events if e.get("event") == "reply"
                                       and e.get("req") == req), None), 15, f"reply to {op}")

    def send(self, *reqs: stream.WireRequest) -> None:
        self.ws.send(stream.encode_send(reqs))

    def tx(self, ref: int) -> dict:
        return self.wait(lambda: next((e for e in self.of("tx") if e.get("ref") == ref), None),
                         15, f"the result of {ref}")

    def close(self) -> None:
        self._connection.__exit__(None, None, None)


def refused(srv: Server, **kw) -> tuple[int, dict]:
    """(status, JSON body) of a refused upgrade."""
    from websockets.exceptions import InvalidStatus

    try:
        Stream(srv, **kw).close()
    except InvalidStatus as e:
        body = e.response.body or b""
        return e.response.status_code, json.loads(body.decode()) if body else {}
    raise AssertionError(f"accepted: {kw}")


def req(ref: int, can_id: int, data: bytes = b"", flags: int = 0, length: int | None = None,
        ) -> stream.WireRequest:
    return stream.WireRequest(ref, can_id, flags, len(data) if length is None else length, 0,
                              0, data)


def test_all() -> None:
    with Server(config()) as srv:
        try:
            _all(srv)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def _all(srv: Server) -> None:
    rest, admin = Api(srv.base, OP_T), Api(srv.base, ADMIN_T)
    for bid in (LAB, PEER):
        running(admin, bid)
    viewer_cookie = session_cookie(signed_in(srv.base, "view"), srv.port)

    # ---------------------------------------------------------------- who may open one
    s = Stream(srv, cookie=viewer_cookie)
    h = s.hello
    assert h["protocol"] == stream.PROTOCOL and h["bus"]["id"] == LAB, h
    assert isinstance(h["session"], int) and h["role"] == "viewer" and h["may_tx"] is False
    assert h["user"] == "view" and h["server_time"] > 0 and "ring" in h["bus"], h
    assert s.ws.subprotocol == stream.SUBPROTOCOL
    s.close()
    assert refused(srv) == (401, {"error": "unauthorized",
                                  "detail": "sign in, or send an API token"})
    st, body = refused(srv, cookie=viewer_cookie, origin="http://attacker.example")
    assert st == 403 and body["error"] == "forbidden", (st, body)
    assert refused(srv, token="s2n_wrong")[0] == 401
    st, body = refused(srv, token=EXPIRED_T)
    assert st == 401 and body["detail"] == "API token expired", body
    st, body = refused(srv, token=VIEW_T, subprotocols=("other.v1",))
    assert st == 400, (st, body)
    assert refused(srv, bid="nosuchbus", token=VIEW_T)[0] == 404
    st, body = refused(srv, bid=OFF, token=VIEW_T)
    assert st == 409 and body["reason"] == "stopped", body
    s = Stream(srv, token=VIEW_T, origin="http://attacker.example")  # (a token: no browser)
    assert s.hello["user"] == "api-token:monitor" and s.hello["role"] == "viewer"
    s.close()
    s = Stream(srv, token=P_OP)
    assert s.hello["user"] == "op" and s.hello["role"] == "operator", s.hello
    s.close()
    print("stream: a session (same site) or a token; 401 / 403 / 404 / 409 / 400 with the "
          "REST API's JSON; hello with the session id and the role  OK")

    # ---------------------------------------------------------------- subscribe, filters
    s = Stream(srv, token=VIEW_T)
    rest.post(f"/buses/{PEER}/send", [{"id": "123", "data": "01"}, {"id": "124"}])
    s.drain(1.0)
    assert s.frames == [], "no frames before the first subscribe"
    reply = s.control("subscribe", filters=[[0x123, 0x7FF], [0x18DA0000 | CAN_EFF_FLAG,
                                                             0x9FFF0000]], errors=False)
    assert reply["ok"] is True and reply["op"] == "subscribe" and reply["req"] == 1, reply
    rest.post(f"/buses/{PEER}/send", [{"id": "123", "data": "02"}, {"id": "124"},
                                      {"id": "18DAF110x", "data": "03"}, {"id": "7DF"}])
    s.wait(lambda: len(s.frames) >= 2, what="two frames")
    s.drain(0.5)
    assert [f.can_id for f in s.frames] == [0x123, 0x18DAF110 | CAN_EFF_FLAG], s.frames
    assert s.frames[0].data == b"\x02" and s.frames[0].origin == 0, s.frames[0]
    for bad in ({"filters": [[1]]}, {"filters": "all"}, {"errors": "yes"}, {"after_seq": -1}):
        r = s.control("subscribe", **bad)
        assert r["ok"] is False and r["error"] == "bad-request", (bad, r)
    r = s.control("nope")
    assert r["ok"] is False and r["error"] == "unknown_op", r
    s.ws.send(stream.encode_ping(12345))
    pong = s.wait(lambda: s.of("pong"), what="pong")[0]
    assert pong["times"][0] == 12345 and pong["times"][1] > 0, pong
    print("subscribe: nothing before it; filters as [[can_id, mask]] with Linux matching; "
          "errors off; bad requests answered; req echoed; PING / PONG  OK")

    # ---------------------------------------------------------------- SEND
    s.send(req(1, 0x123, b"\x01"))
    assert s.tx(1)["result"] == "not-allowed", "a viewer only reads"
    s.close()
    op = Stream(srv, token=OP_T)
    assert op.control("subscribe", filters=[], own=True)["ok"]
    mark = Api(srv.base, VIEW_T).get(f"/buses/{PEER}/status")[1]["ring"]["last_seq"]
    op.send(req(1, 0x111, b"\xAA\xBB"), req(2, 0x7DF | CAN_RTR_FLAG, length=3),
            req(3, 0x112, b"\x00", F_FD), req(4, 0x113, bytes(8), 12 << F_RAW_DLC_SHIFT))
    sent = op.tx(1)
    assert sent["result"] == "sent" and sent["seq"] > 0 and int(sent["ts"]) > 0, sent
    assert op.tx(2)["result"] == "sent" and op.tx(3)["result"] == "fd-on-classic-bus"
    assert op.tx(4)["result"] == "raw-dlc-off", "a DLC of 9..15 needs cc-len8-dlc"
    echo = op.wait(lambda: next((f for f in op.frames if f.seq == sent["seq"]), None),
                   what="the echo")
    assert echo.origin == op.hello["session"] and echo.data == b"\xAA\xBB", echo
    rtr = op.wait(lambda: next((f for f in op.frames if f.can_id & CAN_RTR_FLAG), None))
    assert rtr.length == 3 and rtr.data == b"\0\0\0", rtr   # (the wire pads it)
    got = Api(srv.base, VIEW_T).get(f"/buses/{PEER}/frames?after={mark}")[1]["frames"]
    assert [f["id"] for f in got[:2]] == ["111", "7DF"] and got[1]["rtr"], got
    assert Api(srv.base, VIEW_T).post(f"/buses/{LAB}/lock")[0] == 403
    rest.post(f"/buses/{LAB}/lock", {"kinds": ["tx"], "minutes": 1})
    other = Stream(srv, token=P_OP)
    other.send(req(9, 0x120, b"\x01"))
    assert other.tx(9)["result"] == "locked", "another user's transmit lock"
    rest.delete(f"/buses/{LAB}/lock")
    other.send(req(10, 0x120, b"\x01"))
    assert other.tx(10)["result"] == "sent"
    print("SEND: a tx event per request (sent: seq and time; the echo with this session as "
          "origin); remote request; refused: a viewer's, FD on a classic bus, another "
          "user's lock  OK")

    # ---------------------------------------------------------------- CONTROL ops
    r = op.control("periodic_add", frame={"id": "1B0", "data": "05"}, period_ms=10, count=5)
    assert r["ok"] and isinstance(r["job"], str), r
    until(lambda: sum(1 for f in Api(srv.base, VIEW_T).get(
        f"/buses/{PEER}/frames?after={mark}&limit=10000")[1]["frames"] if f["id"] == "1B0") == 5,
          what="five periodic frames on the peer bus")
    r = op.control("periodic_add", frame={"id": "1B1"}, period_ms=50)
    assert r["ok"], r
    # other data from the next beat on; the same job (its timer goes on)
    upd = op.control("periodic_update", job=r["job"], frame={"id": "1B1", "data": "0A0B"})
    assert upd["ok"] and upd["job"] == r["job"], upd
    until(lambda: any(f["id"] == "1B1" and f["data"].upper() == "0A0B"
                      for f in Api(srv.base, VIEW_T).get(
                          f"/buses/{PEER}/frames?after={mark}&limit=10000")[1]["frames"]),
          what="the periodic frame's new data on the peer bus")
    upd = op.control("periodic_update", job="j999", frame={"id": "1B1"})
    assert upd["ok"] is False and upd["error"] == "not_found", upd
    upd = op.control("periodic_update", job=r["job"], frame={"id": "1B1", "data": "ZZ"})
    assert upd["ok"] is False and upd["error"] == "bad-request", upd
    assert op.control("periodic_remove", job=r["job"])["ok"]
    r = op.control("periodic_remove", job=r["job"])
    assert r["ok"] is False and r["error"] == "not_found", r
    r = op.control("periodic_add", frame={"id": "1B2"}, period_ms=0.01)
    assert r["ok"] is False and r["error"] == "bad-request", r
    seen = len(other.of("lock"))
    r = op.control("lock", kinds=["tx", "config"], minutes=2, note="ws")
    assert r["ok"] and r["lock"]["user"] == "api-token:robot", r
    lock_event = other.wait(lambda: other.of("lock")[seen:], what="the lock event")[0]
    assert lock_event["action"] == "take", lock_event
    assert lock_event["locks"][0]["user"] == "api-token:robot", lock_event
    r = other.control("lock", kinds=["tx"])
    assert r["ok"] is False and r["error"] == "locked", r
    r = op.control("unlock")
    assert r["ok"] and sorted(r["released"]) == ["config", "tx"], r
    other.wait(lambda: other.of("lock")[-1]["locks"] == [], what="the release")
    seen = len(other.of("settings"))
    r = op.control("settings", settings={"restart_ms": 300})
    assert r["ok"] and r["settings"]["wanted"]["restart_ms"] == 300, r
    other.wait(lambda: other.of("settings")[seen:], what="the settings event")
    assert other.of("settings")[-1]["settings"]["wanted"]["restart_ms"] == 300
    r = op.control("settings", settings={"bitrate": 1})
    assert r["ok"] is False and r["error"] == "bad-request", r
    # as PUT .../settings: a TDC mode alone takes the values it can't have back to 0, and
    # CAN FD off takes TDC with it (what an older client sends: the changes on its keys)
    r = op.control("settings", settings={"fd": True, "data_bitrate": 2000000,
                                         "tdc_mode": "manual", "tdcv": 10, "tdco": 15})
    assert r["ok"], r
    r = op.control("settings", settings={"tdc_mode": "auto"})
    w = r["settings"]["wanted"]
    assert r["ok"] and (w["tdc_mode"], w["tdcv"], w["tdco"]) == ("auto", 0, 15), r
    r = op.control("settings", settings={"fd": False, "restart_ms": 300})
    w = r["settings"]["wanted"]
    assert r["ok"] and (w["fd"], w["tdc_mode"], w["tdco"]) == (False, "", 0), r
    assert op.control("flush")["ok"]
    r = op.control("busrestart")
    assert r["ok"] is False and r["error"] == "not-bus-off", r
    r = op.control("status")
    assert r["ok"] and r["bus"]["id"] == LAB, r
    v = Stream(srv, cookie=viewer_cookie)
    for name, extra in (("lock", {"minutes": 1}), ("settings", {"settings": {}}),
                        ("flush", {}), ("periodic_add", {"frame": {"id": "1"}})):
        r = v.control(name, **extra)
        assert r["ok"] is False and r["error"] == "not-allowed", (name, r)
    v.close()
    other.close()
    print("CONTROL: periodic_add (count) / update (the same job) / remove, lock / unlock "
          "(events with every lock), settings (events), flush, busrestart, status; a viewer "
          "may do none  OK")

    # ---------------------------------------------------------------- ring replay
    viewer_api = Api(srv.base, VIEW_T)
    start = viewer_api.get(f"/buses/{LAB}/status")[1]["ring"]["last_seq"]
    rest.post(f"/buses/{PEER}/send", [{"id": "130", "data": "%02x" % i} for i in range(20)])
    until(lambda: viewer_api.get(f"/buses/{LAB}/status")[1]["ring"]["last_seq"] >= start + 20)
    r2 = Stream(srv, token=VIEW_T)
    r = r2.control("subscribe", filters=[], after_seq=start)
    assert r["ok"] and r["replayed"] >= 20 and r["missed"] == 0 and r["reset"] is False, r
    reply_at = len(r2.frames)
    rest.post(f"/buses/{PEER}/send", [{"id": "131", "data": "%02x" % i} for i in range(5)])
    until(lambda: viewer_api.get(f"/buses/{LAB}/status")[1]["ring"]["last_seq"] >= start + 25)
    last = viewer_api.get(f"/buses/{LAB}/status")[1]["ring"]["last_seq"]
    r2.wait(lambda: r2.frames and r2.frames[-1].seq >= last, what="the live frames")
    seqs = [f.seq for f in r2.frames]
    assert reply_at == 0, "the reply comes before the replayed frames"
    assert seqs == list(range(start + 1, last + 1)), (start, last, seqs[:5], seqs[-5:])
    assert [f.data[0] for f in r2.frames if f.can_id == 0x130] == list(range(20))
    r2.close()
    # a number past the bus's last frame: from before it started anew (it counts from 1
    # again), so every frame it has is after it, and the live ones are not held back
    r3 = Stream(srv, token=VIEW_T)
    r = r3.control("subscribe", filters=[], after_seq=last + 10_000_000)
    assert r["ok"] and r["reset"] is True and r["missed"] is None, r
    assert r["first_seq"] >= 1 and r["last_seq"] >= last, (r, last)
    assert r["replayed"] == r["last_seq"] - r["first_seq"] + 1, r   # the whole ring
    r3.wait(lambda: r3.frames and r3.frames[-1].seq >= last, what="the ring's frames")
    rest.post(f"/buses/{PEER}/send", [{"id": "132", "data": "01"}])
    r3.wait(lambda: any(f.can_id == 0x132 for f in r3.frames), what="a live frame")
    seqs = [f.seq for f in r3.frames]
    assert seqs == list(range(r["first_seq"], seqs[-1] + 1)), (seqs[:5], seqs[-5:])
    r3.close()
    print("replay: after_seq gives the ring's frames, then the live ones: every seq once, in "
          "order, none missing; one from before the bus started anew says `reset`  OK")

    # ---------------------------------------------------------------- limits, access, restart
    four = [Stream(srv, token=OP_T) for _ in range(3)]   # (and `op`)
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect
    with connect(f"ws://127.0.0.1:{srv.port}/api/v1/can/buses/{LAB}/stream",
                 additional_headers={"Authorization": f"Bearer {OP_T}"},
                 subprotocols=[stream.SUBPROTOCOL], open_timeout=10) as ws:
        try:
            ws.recv(timeout=10)
            raise AssertionError("a fifth stream of one user was let in")
        except ConnectionClosed as e:
            assert e.rcvd is not None and e.rcvd.code == 1013, e
    for x in four:
        x.close()
    personal = Stream(srv, token=P_VIEW)
    st, _h, page = signed_in(srv.base, "admin").post("/settings/access-tokens/revoke",
                                                     {"id": "00000000000000b2"})
    assert st == 200 and "revoked" in page, st
    personal.wait(lambda: personal.closed_code == 4002 or None, 10, "the 4002 close")
    assert admin.post(f"/buses/{LAB}/restart")[0] == 200
    op.wait(lambda: op.closed_code is not None or None, 10, "the close")
    assert op.closed_code == 4001 and op.of("closed")[-1]["reason"] == "stopped", op.events[-3:]
    running(admin, LAB)
    print("limits: a fifth stream of one user on a bus is closed (1013); a revoked token "
          "closes its stream (4002); a bus restart closes it (closed event, 4001)  OK")

    client_package(srv, rest)


class _FakeBackend:
    """An adapter that hands the hub the frames a test feeds it, at once."""

    confirms_tx = True

    def __init__(self) -> None:
        import collections
        import threading

        self._cv = threading.Condition()
        self._queue: collections.deque = collections.deque()

    def feed(self, count: int, can_id: int = 0x321) -> None:
        from ser2netweb.can.backend import RawRx

        with self._cv:
            for i in range(count):
                self._queue.append(RawRx(time.time_ns(), 0, can_id, 0, 2,
                                         (i & 0xFFFF).to_bytes(2, "big"), False, 0))
            self._cv.notify_all()

    def open(self) -> None:
        pass

    def close(self) -> None:
        pass

    def recv(self, timeout: float) -> list:
        with self._cv:
            if not self._queue:
                self._cv.wait(timeout)
            return [self._queue.popleft() for _ in range(min(256, len(self._queue)))]

    def send(self, can_id, flags, length, data) -> None:
        pass

    def link_info(self):
        from ser2netweb.can.backend import LinkInfo
        return LinkInfo(state="error-active", up=True, name="fake")

    def apply(self, settings) -> None:
        pass

    def flush_tx(self) -> None:
        pass

    def restart(self) -> None:
        pass


class _Socket:
    """The ASGI side of a WebSocket whose client takes what is sent only while `open` is
    set (a client that stopped reading: its socket buffers are full)."""

    def __init__(self) -> None:
        import asyncio

        self.inbox: asyncio.Queue = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.open = asyncio.Event()
        self.open.set()
        self.sent: list[bytes] = []
        self.closed: int | None = None

    async def receive(self) -> dict:
        return await self.inbox.get()

    async def send(self, message: dict) -> None:
        if message["type"] in ("websocket.send", "websocket.close"):
            await self.open.wait()
        if message["type"] == "websocket.send":
            self.sent.append(message["bytes"])
        elif message["type"] == "websocket.close":
            self.closed = message.get("code")

    def items(self) -> tuple[list, list[dict]]:
        frames, events = [], []
        for m in self.sent:
            if m[0] == stream.FRAMES:
                frames += stream.decode_frames(m)
            elif m[0] == stream.EVENT:
                events.append(stream.decode_json(m, stream.EVENT))
        return frames, events


def test_slow_reader() -> None:
    """In process, with a client socket the test holds shut: what the server can't keep for
    a slow reader (?buffer=1000) is reported as lost, in place, and received + lost is
    exactly what the bus carried; a reader that takes nothing while its frames are being
    dropped is closed after STALL_S (made 1 s here)."""
    import asyncio
    import logging
    import types

    from starlette.websockets import WebSocket

    from ser2netweb.can.hub import CanHub
    from ser2netweb.config import AppConfig
    from ser2netweb.web.routes import can_stream

    cfg = AppConfig.from_dict(config())
    bus = cfg.get_can_bus(LAB)
    backend = _FakeBackend()
    hub = CanHub(bus, backend_factory=lambda b: backend, log=logging.getLogger("can-ws-test"))
    logs: list[str] = []
    state = types.SimpleNamespace(
        config=cfg, can=types.SimpleNamespace(hub=lambda bid: hub if bid == LAB else None),
        api_auth_failures=types.SimpleNamespace(note=lambda *a, **k: None),
        api_token_used={}, revoked_sessions=None, log=logs.append,
        log_refused=lambda key, msg: logs.append(msg))
    endpoint = can_stream.stream_route(types.SimpleNamespace(state=state)).endpoint

    def scope() -> dict:
        return {"type": "websocket", "scheme": "ws", "server": ("127.0.0.1", 8080),
                "client": ("127.0.0.1", 50000), "path": f"/api/v1/can/buses/{LAB}/stream",
                "raw_path": b"", "query_string": b"buffer=1000", "root_path": "",
                "headers": [(b"host", b"127.0.0.1:8080"),
                            (b"authorization", f"Bearer {VIEW_T}".encode())],
                "subprotocols": [stream.SUBPROTOCOL], "path_params": {"bid": LAB},
                "extensions": {"websocket.http.response": {}}}

    async def wait(predicate, timeout: float = 20.0, what: str = "") -> None:
        end = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > end:
                raise AssertionError(f"timed out waiting for {what}")
            await asyncio.sleep(0.02)

    async def connect() -> tuple[_Socket, asyncio.Task]:
        sock = _Socket()
        task = asyncio.create_task(endpoint(WebSocket(scope(), sock.receive, sock.send)))
        await wait(lambda: sock.items()[1], what="hello")
        sock.inbox.put_nowait({"type": "websocket.receive", "bytes": stream.encode_control(
            "subscribe", req=1, filters=[])})
        # (the reply itself: the hub's `state` event may come before it, and what the bus
        # carries before the subscribe took effect is not for this client)
        await wait(lambda: any(e["event"] == "reply" and e["req"] == 1
                               for e in sock.items()[1]), what="the subscribe reply")
        return sock, task

    async def main() -> None:
        hub.start()
        await wait(lambda: hub.state == "running", what="the hub running")
        try:
            # ---- a reader that pauses: loss reported, accounted for exactly
            sock, task = await connect()
            session = next(s for s in hub.sessions() if s.kind == "native")
            sock.open.clear()
            backend.feed(6000)
            await wait(lambda: hub.snapshot()["totals"]["rx"] >= 6000, what="6000 frames")
            await wait(lambda: session.sink.pending() == 0 or session.sink.lost > 0)
            sock.open.set()
            await wait(lambda: len(sock.items()[0]) + sum(
                e["count"] for e in sock.items()[1] if e["event"] == "lost") >= 6000,
                what="every frame received or reported lost")
            frames, events = sock.items()
            lost = sum(e["count"] for e in events if e["event"] == "lost")
            assert 0 < lost < 6000 and len(frames) + lost == 6000, (len(frames), lost)
            seqs = [f.seq for f in frames]
            assert seqs == sorted(set(seqs)) and seqs[-1] == 6000, seqs[-3:]
            # the reports are where the frames went missing: each one counts a gap
            gaps, last, pending = 0, 0, 0
            for m in sock.sent:
                if m[0] == stream.EVENT and stream.decode_json(m, stream.EVENT)[
                        "event"] == "lost":
                    pending += stream.decode_json(m, stream.EVENT)["count"]
                elif m[0] == stream.FRAMES:
                    for f in stream.decode_frames(m):
                        assert f.seq - last - 1 == (pending if f.seq - last > 1 else 0), (
                            f.seq, last, pending)
                        gaps += pending
                        pending, last = 0, f.seq
            assert gaps == lost, (gaps, lost)
            print(f"slow reader: {len(frames)} received + {lost} lost = the 6000 frames the "
                  "bus carried; each loss reported where it happened  OK")
            # ---- a reader that takes nothing while its frames are dropped: closed
            can_stream.STALL_S, can_stream.CLOSE_WAIT_S = 1.0, 0.5
            sock.open.clear()
            stuck = time.monotonic()
            # the bus goes on carrying frames (one burst could be dropped whole before the
            # send that blocks even starts, on a computer slower than the feed)
            while not task.done():
                assert time.monotonic() - stuck < 20, "the stuck reader is still served"
                backend.feed(200)
                await asyncio.wait({task}, timeout=0.05)
            await task
            assert time.monotonic() - stuck >= can_stream.STALL_S, "closed before STALL_S"
            assert any("took nothing for 1 s" in line for line in logs), logs[-3:]
            assert session.closed, "its session ends with it"
            print("stuck reader: closed after STALL_S without taking anything while its "
                  "frames were dropped  OK")
        finally:
            hub.stop()

    asyncio.run(main())


def client_package(srv: Server, rest: Api) -> None:
    """The ser2netweb-can client against this server."""
    from ser2netweb_can import Event, SyncCanClient, outgoing

    with SyncCanClient(srv.base, "lab", OP_T, reconnect=True) as c:
        assert c.bus_id == LAB and c.client.session is not None
        rest.post(f"/buses/{PEER}/send", {"id": "155", "data": "AB"})
        until(lambda: any(getattr(f, "can_id", None) == 0x155 for f in [c.recv(0.2)]),
              15, "a frame from the peer")
        (res,) = c.send([outgoing(0x156, b"\x01\x02")])
        assert res.ok and res.seq > 0, res
        job = c.periodic_add(outgoing(0x157, b"\x02"), 0.02, count=3)
        assert job.server_id, job
        # new data for a running job (python-can's modify_data): the same job goes on
        beat = c.periodic_add(outgoing(0x159, b"\x01"), 0.02)
        first_id = beat.server_id
        c.periodic_update(beat, outgoing(0x159, b"\x0F"))
        assert beat.server_id == first_id, beat

        def updated() -> bool:
            frames = rest.get(f"/buses/{PEER}/frames?after=0&limit=10000")[1]["frames"]
            return any(f["id"] == "159" and f["data"].upper() == "0F" for f in frames)

        until(updated, 15, "the periodic frame's new data")
        c.periodic_remove(beat)
        lock = c.lock(1, "client")
        assert lock["ok"] and lock["lock"]["user"] == "api-token:robot", lock
        assert c.unlock()["ok"]
        assert c.settings(restart_ms=150)["ok"]
        assert rest.post(f"/buses/{LAB}/restart")[0] == 200

        def back() -> bool:
            item = c.recv(0.2)
            return isinstance(item, Event) and item.kind == "reconnected"

        until(back, 30, "the client connected again")
        # the restarted bus numbers its frames from 1 again: the client says so (its
        # since changed) and takes the new run from its start
        def reset_told() -> bool:
            item = c.recv(0.2)
            assert not isinstance(item, Event) or item.kind != "gap" or item.data["reset"], item
            return isinstance(item, Event) and item.kind == "gap"

        until(reset_told, 10, "the gap event of the new run")
        rest.post(f"/buses/{PEER}/send", {"id": "158", "data": "CD"})
        until(lambda: any(getattr(f, "can_id", None) == 0x158 for f in [c.recv(0.2)]),
              15, "a frame after the reconnect")
    # the command's lock and unlock (REST): the end it prints is the server's lock's
    import io
    import tempfile

    from ser2netweb_can import cli
    with tempfile.TemporaryDirectory() as tmp:
        common = ["--config", os.path.join(tmp, "none.ini"), "--url", srv.base, "--token", OP_T]
        out, err = io.StringIO(), io.StringIO()
        assert cli.main([*common, "lock", "lab", "--minutes", "5", "--note", "cli"], out,
                        err) == 0, err.getvalue()
        (held,) = rest.get(f"/buses/{LAB}/status")[1]["locks"]
        end = time.strftime("%H:%M", time.localtime(held["until"]))
        assert out.getvalue() == f"lab: locked (tx, config) until {end}\n", out.getvalue()
        assert held["note"] == "cli" and held["user"] == "api-token:robot", held
        assert cli.main([*common, "unlock", "lab"], io.StringIO(), err) == 0, err.getvalue()
        assert rest.get(f"/buses/{LAB}/status")[1]["locks"] == []
    print("client package: by name, receive, send (result with seq), periodic (new data on "
          "the fly), lock, settings, reconnect after a bus restart (told as a new run); the "
          "command's lock prints the lock's end  OK")


def main() -> None:
    test_slow_reader()
    test_all()
    print("\nPASS: the CAN stream")


if __name__ == "__main__":
    main()
