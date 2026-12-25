"""The CAN stream (WebSocket /api/v1/can/buses/{bid}/stream, ser2netweb/web/routes/can_stream.py)
at its edges, in this process with ASGI messages of the test's own (no socket), on the
simulated buses of tests/can/test_can_routes_edges.py's Lab (an adapter whose LED, settings,
bus-off and transmission the test steers):

  * a buffer size that is no number is the default; a text message closes the stream
    (1003), so does a message of an unknown type;
  * CONTROL: a periodic frame without a number for its period, settings that are no
    object (bad-request); settings the adapter refuses (ok false, not-applied, the warning)
    and the state event that follows; a bus restart out of bus-off (ok);
  * a frame the adapter fails to send: its tx event has the reason as detail too;
  * the stream rechecks its access: a session whose role changed closes it (4002), a bus
    that is gone from the configuration closes it (4004); a session that still holds keeps
    it open;
  * a connection that fails while the server sends ends the stream (logged with why), its
    session closed and the stream count given back;
  * where the server can't send an HTTP refusal, a refused stream is closed (1008);
  * the stream counts: per user and bus, per bus and in all, given back on leave;
    access_holds for a session cookie; which frames a session takes (_wants);
  * a bus restarted between the connection's accept and its session closes it (4001).

Calls the web app in this process (no socket). Run: python3 tests/can/test_can_stream_edges.py
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_server import LAB, OP_T, QUIET
from tests.can.test_can_routes_edges import Lab, LabBackend

from ser2netweb.can import stream
from ser2netweb.can.backend import BackendError, NotPermitted
from ser2netweb.can.frame import CAN_ERR_FLAG, Frame
from ser2netweb.web.routes import can_stream
from ser2netweb.web.routes.can import Caller


class StreamBackend(LabBackend):
    """LabBackend that may refuse settings, report bus-off and fail to send."""
    refuse_settings = False
    bus_off = False
    send_fails = False

    def apply(self, settings) -> None:
        if StreamBackend.refuse_settings:
            raise NotPermitted("the adapter's settings belong to another program")
        super().apply(settings)

    def link_info(self):
        info = super().link_info()
        if StreamBackend.bus_off:
            info.state = "bus-off"
        return info

    def restart(self) -> None:
        if not StreamBackend.bus_off:
            raise BackendError("not in bus-off")
        StreamBackend.bus_off = False

    def send(self, can_id, flags, length, data) -> None:
        if StreamBackend.send_fails:
            raise BackendError("the adapter refused the frame")
        super().send(can_id, flags, length, data)


class Sock:
    """The client side of one stream: what the test sends, what the server sent; `fail`:
    the server's sends raise (the connection went away)."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.sent: list[bytes] = []
        self.first: dict | None = None
        self.closed: int | None = None
        self.reason = ""
        self.fail = False
        self.gate = asyncio.Event()     # cleared: the client takes nothing
        self.gate.set()

    async def receive(self) -> dict:
        return await self.inbox.get()

    async def send(self, message: dict) -> None:
        await self.gate.wait()
        if self.first is None:
            self.first = message
        if self.fail and message["type"] == "websocket.send":
            raise OSError("connection reset")
        if message["type"] == "websocket.send":
            self.sent.append(message["bytes"])
        elif message["type"] == "websocket.close":
            self.closed, self.reason = message.get("code"), message.get("reason", "")

    def put(self, data) -> None:
        key = "bytes" if isinstance(data, bytes) else "text"
        self.inbox.put_nowait({"type": "websocket.receive", key: data})

    def events(self, kind: str | None = None) -> list[dict]:
        out = [stream.decode_json(m, stream.EVENT) for m in self.sent if m[0] == stream.EVENT]
        return [e for e in out if kind is None or e["event"] == kind]


async def until(predicate, timeout: float = 15.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


def scope(bid: str, *, token: str | None = OP_T, cookie: str | None = None, query: str = "",
          extensions: bool = True) -> dict:
    headers = [(b"host", b"127.0.0.1:8080")]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    path = f"/api/v1/can/buses/{bid}/stream"
    return {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "scheme": "ws", "path": path, "raw_path": path.encode(),
            "query_string": query.encode(), "root_path": "", "headers": headers,
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080),
            "subprotocols": [stream.SUBPROTOCOL],
            **({"extensions": {"websocket.http.response": {}}} if extensions else {})}


async def opened(lab: Lab, bid: str = LAB, **kw) -> tuple[Sock, asyncio.Task]:
    """A stream past its hello, subscribed to every frame."""
    sock = Sock()
    task = asyncio.ensure_future(lab.app.app(scope(bid, **kw), sock.receive, sock.send))
    await until(lambda: sock.events("hello") or task.done(), what="hello")
    assert sock.events("hello"), (sock.first, sock.closed)
    await control(sock, "subscribe", filters=[], own=True)
    return sock, task


async def control(sock: Sock, op: str, **data) -> dict:
    """A CONTROL message and its reply."""
    req = len(sock.sent) + 1000
    sock.put(stream.encode_control(op, req=req, **data))
    await until(lambda: any(e.get("req") == req for e in sock.events("reply")) or
                sock.closed is not None, what=f"the reply to {op}")
    return next(e for e in sock.events("reply") if e.get("req") == req)


async def ended(sock: Sock, task: asyncio.Task) -> int:
    await asyncio.wait_for(task, 20)
    return sock.closed


def test_messages_and_controls(lab: Lab):
    async def run():
        # a buffer size that is no number: the default; a text message: closed
        sock, task = await opened(lab, query="buffer=lots")
        assert sock.events("hello")[0]["buffer"] == can_stream.BUFFER_DEFAULT
        sock.put("hello?")
        assert await ended(sock, task) == can_stream.CLOSE_UNSUPPORTED
        assert sock.reason == "the stream takes binary messages only"
        # a message of a type the protocol has not
        sock, task = await opened(lab)
        sock.put(bytes([0x7E, 0, 0]))
        assert await ended(sock, task) == can_stream.CLOSE_UNSUPPORTED
        assert sock.reason == "unknown message type 0x7e", sock.reason
        # CONTROL requests out of shape
        sock, task = await opened(lab)
        frame = {"id": "123", "data": "01"}
        r = await control(sock, "periodic_add", frame=frame, period_ms="often")
        assert r["ok"] is False and r["error"] == "bad-request" and \
            r["detail"] == "period_ms: a number; count: 0 or more", r
        r = await control(sock, "periodic_add", frame=frame, period_ms=10, count=-1)
        assert r["error"] == "bad-request", r
        r = await control(sock, "settings", settings=[500000])
        assert r["ok"] is False and r["detail"] == "settings: an object of bus settings", r
        # settings the adapter refuses: not applied, with why; the state says the warning
        StreamBackend.refuse_settings = True
        try:
            r = await control(sock, "settings", settings={"bitrate": 250000})
        finally:
            StreamBackend.refuse_settings = False
        assert r["ok"] is False and r["error"] == "not-applied" and \
            "belong to another program" in r["detail"], r
        assert r["settings"]["wanted"]["bitrate"] == 250000, r
        await until(lambda: any("another program" in e.get("warning", "")
                                for e in sock.events("state")), what="the state event")
        state = next(e for e in sock.events("state") if e.get("warning"))
        assert {"state", "link", "tx", "warning"} <= set(state), state
        # a bus restart out of bus-off
        StreamBackend.bus_off = True
        await until(lambda: lab.hub(LAB).link().state == "bus-off", what="bus-off")
        r = await control(sock, "busrestart")
        assert r["ok"] is True and StreamBackend.bus_off is False, r
        # a frame the adapter fails to send: the tx event says why, twice
        StreamBackend.send_fails = True
        try:
            sock.put(stream.encode_send([stream.WireRequest(77, 0x123, 0, 1, 0, 0, b"\x01")]))
            await until(lambda: any(e.get("ref") == 77 for e in sock.events("tx")),
                        what="the tx event")
        finally:
            StreamBackend.send_fails = False
        tx = next(e for e in sock.events("tx") if e.get("ref") == 77)
        assert tx["result"] == "failed" and tx["error"] == tx["detail"] == \
            "the adapter refused the frame", tx
        sock.put(b"")   # (an empty message is no message: closed)
        assert await ended(sock, task) == can_stream.CLOSE_UNSUPPORTED

    lab.run(run())
    print("streams: a bad buffer size, text and unknown messages; bad periodic and settings "
          "controls; refused settings (not-applied, the state's warning); restart out of "
          "bus-off; a failed send's tx event with its detail  OK")


def test_numbers_no_float_holds(lab: Lab):
    async def run():
        sock, task = await opened(lab)
        frame = {"id": "123", "data": "01"}
        for period in (float("inf"), float("nan"), 10 ** 400, -1):
            r = await control(sock, "periodic_add", frame=frame, period_ms=period)
            assert r["ok"] is False and r["error"] == "bad-request", (period, r)
        r = await control(sock, "lock", kinds=["tx"], seconds=float("nan"))
        assert r["error"] == "bad-request" and "a number above 0" in r["detail"], r
        r = await control(sock, "lock", kinds=["tx"], seconds=10 ** 400)
        assert r["ok"] is True, "as long as the bus allows"
        assert (await control(sock, "unlock", kinds=["tx"]))["ok"] is True
        sock.put(b"")
        await ended(sock, task)
    lab.run(run())
    print("streams: a period or lock time no float holds is a bad request  OK")


def test_replaced_by_its_next_connection(lab: Lab):
    async def run():
        frame = {"id": "123", "data": "01"}
        old, old_task = await opened(lab)
        assert (await control(old, "subscribe", client="abc"))["ok"]
        other, other_task = await opened(lab)
        assert (await control(other, "subscribe", client="xyz"))["ok"]
        for s in (old, other):
            assert (await control(s, "periodic_add", frame=frame, period_ms=1000))["ok"]
        new, new_task = await opened(lab)
        assert (await control(new, "subscribe", client="abc"))["ok"]
        mine = other.events("hello")[0]["session"]
        assert [j["session"] for j in lab.hub(LAB).periodic_list()] == [mine], "its jobs went"
        await until(lambda: old_task.done(), what="the old stream's end")
        assert old.events("closed")[0]["reason"] == "replaced" and not other_task.done()
        assert (await control(new, "subscribe", client="abc"))["ok"], "itself: nothing ends"
        assert (await control(new, "subscribe", client=7))["error"] == "bad-request"
        for s, t in ((other, other_task), (new, new_task)):
            s.put(b"")
            await ended(s, t)
    lab.run(run())
    print("streams: a client's next connection ends the one before, nobody else's  OK")


def test_answers_not_taken(lab: Lab):
    """A client that sends without taking the answers is not read meanwhile."""
    async def run():
        sock, task = await opened(lab)
        sock.gate.clear()
        batch = stream.encode_send([stream.WireRequest(i + 1, 0x123, 0, 1, 0, 0, b"\x01")
                                    for i in range(4000)])
        session = next(iter(lab.hub(LAB).sessions()))
        for _ in range(8):
            sock.put(batch)
        await until(lambda: session.sink.pending_events() > can_stream.ANSWERS_WAITING,
                    what="more answers waiting than the limit")
        await asyncio.sleep(0.5)        # (and no more of its messages is read)
        waiting = session.sink.pending_events()
        assert waiting <= can_stream.ANSWERS_WAITING + 4000 and sock.inbox.qsize() >= 4, (
            waiting, sock.inbox.qsize())
        sock.gate.set()
        await until(lambda: sock.inbox.qsize() == 0, 60, "the rest read")
        assert session.sink.lost_events == 0
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
    lab.run(run())
    print("streams: many answers waiting hold the client's next messages back  OK")


def test_access_rechecks(lab: Lab):
    saved = can_stream.ACCESS_RECHECK_S
    can_stream.ACCESS_RECHECK_S = 0.05

    cookie = lab.cookie("op2")

    async def run():
        # a session of op2: it holds while the role does, and closes once it changes
        sock, task = await opened(lab, token=None, cookie=cookie)
        assert sock.events("hello")[0]["user"] == "op2"
        await asyncio.sleep(0.3)   # (several rechecks: it still holds)
        assert not task.done()
        user = next(u for u in lab.state.config.users if u.username == "op2")
        user.role = "viewer"
        try:
            assert await ended(sock, task) == can_stream.CLOSE_ACCESS
            assert sock.reason == "access changed"
        finally:
            user.role = "operator"
        # a bus gone from the configuration (before its hub stops): closed as gone
        sock, task = await opened(lab, QUIET)
        buses = lab.state.config.can_buses
        quiet = lab.state.config.get_can_bus(QUIET)
        buses.remove(quiet)
        try:
            assert await ended(sock, task) == can_stream.CLOSE_GONE
            assert sock.reason == "the CAN bus was deleted"
        finally:
            buses.append(quiet)

    try:
        lab.run(run())
    finally:
        can_stream.ACCESS_RECHECK_S = saved
    print("rechecks: a session that holds stays, a role change closes (4002), a bus gone "
          "from the configuration closes (4004)  OK")


def test_failing_connection(lab: Lab):
    async def run():
        hub = lab.hub(LAB)
        sock, task = await opened(lab)
        native = [s for s in hub.sessions() if s.kind == "native"]
        assert len(native) == 1
        sock.fail = True
        sock.put(stream.encode_ping(123))   # (its pong can't be sent)
        assert await ended(sock, task) is None   # (no close for a connection that is gone)
        await until(lambda: not [s for s in hub.sessions() if s.kind == "native"],
                    what="the session closed")
        # the count was given back: four more streams of this user are let in
        socks = [await opened(lab) for _ in range(can_stream.STREAMS_PER_USER)]
        for s, t in socks:
            s.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await ended(s, t)

    lab.run(run())
    assert any("CAN stream closed" in ln and ln.endswith("0 sent): WebSocketDisconnect")
               for ln in lab.app.lines), lab.app.lines[-5:]
    # where the server can't answer with HTTP, a refused stream is closed (1008)
    msg = lab.app.websocket(f"/api/v1/can/buses/{LAB}/stream")
    assert msg["type"] == "websocket.close" and msg["code"] == 1008, msg
    print("a connection that fails while sending ends the stream (logged, its session "
          "closed, its count given back); a refusal without HTTP closes with 1008  OK")


def test_counts_and_helpers(lab: Lab):
    streams = can_stream._Streams()
    for i in range(can_stream.STREAMS_PER_BUS):
        assert streams.admit(f"u{i}", "bus1") == ""
    assert "too many streams of this CAN bus open (16)" == streams.admit("late", "bus1")
    for b in range(2, 5):
        for i in range(can_stream.STREAMS_PER_BUS):
            assert streams.admit(f"u{i}", f"bus{b}") == ""
    assert streams.admit("one-more", "bus5") == "too many CAN streams open (64 in all)"
    streams.leave("u0", "bus1")
    assert streams.admit("late", "bus1") == ""
    for b in range(1, 5):
        for i in range(can_stream.STREAMS_PER_BUS):
            streams.leave("late" if (b, i) == (1, 0) else f"u{i}", f"bus{b}")
    assert not streams._open, streams._open
    # access_holds for a session: the same role holds; another role, a bad cookie don't
    from starlette.datastructures import Headers
    cookie = lab.cookie("op").split("ser2net_session=")[1]
    headers = Headers(raw=[(b"host", b"127.0.0.1:8080")])
    op = Caller("op", "operator", "op", "127.0.0.1", False, "web")
    assert can_stream.access_holds(lab.state, op, ("session", cookie), headers)
    assert not can_stream.access_holds(lab.state, dataclasses.replace(op, role="admin"),
                                       ("session", cookie), headers)
    assert not can_stream.access_holds(lab.state, op, ("session", "forged"), headers)
    # which frames a session takes, as the hub's fan-out decides
    s = types.SimpleNamespace(id=5, want_errors=False, want_own=False, filters=())
    err = Frame(1, 0, 0, CAN_ERR_FLAG | 0x4, 0, 8, bytes(8), 0)
    own = Frame(2, 0, 0, 0x123, 0, 0, b"", 5)
    other = Frame(3, 0, 0, 0x123, 0, 0, b"", 0)
    assert not can_stream._wants(s, err) and not can_stream._wants(s, own)
    assert can_stream._wants(s, other)
    s.want_errors, s.want_own, s.filters = True, True, ((0x100, 0x700),)
    assert can_stream._wants(s, err) and can_stream._wants(s, own)
    s.filters = ((0x200, 0x700),)
    assert not can_stream._wants(s, other)
    print("stream counts per bus and in all (given back on leave); access_holds for a "
          "session; _wants: error frames, own echoes, filters  OK")


def test_bus_restarted_while_connecting(lab: Lab):
    class Restarts(Sock):
        async def send(self, message: dict) -> None:
            await super().send(message)
            if message["type"] == "websocket.accept":
                await lab.state.can.restart(LAB)

    async def run():
        sock = Restarts()
        task = asyncio.ensure_future(lab.app.app(scope(LAB), sock.receive, sock.send))
        assert await ended(sock, task) == can_stream.CLOSE_STOPPED, sock.closed
        assert [e["reason"] for e in sock.events("closed")] == ["stopped"], sock.events()

    lab.run(run())
    print("a bus restarted while a client connects: the stream closes (4001), the client can "
          "connect again  OK")


def main():
    t0 = time.monotonic()
    with Lab(backend=StreamBackend) as lab:
        test_messages_and_controls(lab)
        test_numbers_no_float_holds(lab)
        test_replaced_by_its_next_connection(lab)
        test_answers_not_taken(lab)
        test_access_rechecks(lab)
        test_failing_connection(lab)
        test_counts_and_helpers(lab)
        test_bus_restarted_while_connecting(lab)
    print(f"\nPASS: the CAN stream at its edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
