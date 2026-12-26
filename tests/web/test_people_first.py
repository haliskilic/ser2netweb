"""People come first on a line (ser2netweb/desk.py with the routes), what is easily missed:

  * a person's job runs, however long it only waits (a sequence's pause, a repeating command, a
    replay, periodic frames, a job that holds the port): an assistant token's action and its restart
    are refused, `in_use` names the job and who started it; also when the job begins while the
    restart waits for its turn;
  * a restart that was let go and waits for its turn doesn't happen any more once a person took
    the line over, kept assistants off it or paused them all: neither a mapping's nor a bus's;
  * a viewer's frames on a CAN bus's stream, which the hub refuses, take nothing from anybody; an
    operator's do, and the audit log doesn't say that they were sent;
  * a mapping put back to its default from another cluster node counts as a person's action;
  * a desk that fails keeps no person from a line (the console, a restart, frames, a changed
    setting, the lists): the log says so once in a while; an assistant's action never goes on
    then.

The app runs in this process (tests/_asgi.py), the boards are TCP servers, the CAN buses simulated.

Run:  python tests/web/test_people_first.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests.can.test_can_stream_edges import Sock, until
from tests.cluster.test_cluster_peer_calls import signed_headers
from tests.web.test_device_calls import BUS, CONFIG, MINE, OTHER, Lab, C, M

from ser2netweb.can import stream
from ser2netweb.desk import Desk, Refused
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.engine.cluster import wire_id

KEY = "peoplefirst-key-1234567890"
A, B = f"m-{MINE}", f"c-{BUS}"


class People(Lab):
    async def ui(self, user: str, method: str, path: str, body=None, fields=None):
        """A call of the web UI by an account."""
        st, _h, text = await self.app._call(
            method, path, fields, {"Cookie": self.cookie(user) + "; ser2net_csrf=t0k3n",
                                   "X-CSRF-Token": "t0k3n", "Accept-Language": "en"},
            "10.0.0.9", "127.0.0.1:8080", body)
        return st, json.loads(text) if text.startswith("{") else text

    async def stop_jobs(self) -> None:
        jobs = self.state.sequences
        for job in jobs.running_on(MINE):
            jobs.stop(job.id, job.who)
        await until(lambda: not jobs.running_on(MINE), what="the jobs' end")

    async def refused(self, path: str, body=None) -> dict:
        st, got, h = await self.call("free", "POST", path, body)
        assert (st, got["error"]) == (409, "in_use"), (path, st, got)
        assert "retry_s" not in got and not any(k == b"retry-after" for k, _v in h), got
        return got

    async def stream(self, user: str) -> tuple[Sock, asyncio.Task]:
        """The CAN bus's stream as its page opens it."""
        sock, path = Sock(), f"/api/v1/can/buses/{BUS}/stream"
        task = asyncio.ensure_future(self.app.app({
            "type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "scheme": "ws", "path": path, "raw_path": path.encode(),
            "query_string": b"", "root_path": "", "client": ("10.0.0.9", 5),
            "server": ("127.0.0.1", 8080), "subprotocols": [stream.SUBPROTOCOL],
            "headers": [(b"host", b"127.0.0.1:8080"), (b"origin", b"http://127.0.0.1:8080"),
                        (b"cookie", self.cookie(user).encode())]}, sock.receive, sock.send))
        await until(lambda: sock.events("hello") or task.done(), what="hello")
        assert not task.done(), (sock.first, sock.closed)
        return sock, task


def frame(data: bytes) -> bytes:
    return stream.encode_send([stream.WireRequest(7, 0x123, 0, len(data), 0, 0, data)])


async def test_jobs(lab: People) -> None:
    hub = lab.state.can.hub(BUS)
    waits = {"name": "Night test", "steps": [{"type": "wait", "text": "done", "timeout_s": 500}]}

    async def serial(body) -> None:
        lab.fresh()
        st, got = await lab.ui("eve", "POST", "/api/console/run", {"mapping": MINE, **body})
        assert st == 202, (st, got)
        job = lab.state.sequences.get(got["job"]["id"])
        lab.desk._acted.clear()   # (her click was more than a minute ago)
        opens = lab.mine.opens
        try:
            for path, more in (("/exchange", {"text": "ver"}), ("/restart", None)):
                said = (await lab.refused(M + path, more))["detail"]
                assert "started by eve" in said and job.title in said, said
            assert job.running and lab.mine.opens == opens, "it runs on"
        finally:
            await lab.stop_jobs()
        lab.fresh()
        st, got, _h = await lab.call("free", "POST", M + "/exchange",
                                     {"text": "ver", "timeout_s": 0.2})
        assert (st, got["error"]) == (504, "no_reply"), (st, got)
    await serial({"sequence": waits})
    await serial({"command": {"name": "Ping", "text": "p", "repeat_s": 60}})

    # what a person's page sends on a CAN bus again and again, and jobs there
    async def can(path, body, gone) -> None:
        lab.fresh()
        st, got = await lab.ui("eve", "POST", f"/api/can/buses/{BUS}{path}", body)
        assert st in (200, 201), (path, st, got)
        lab.desk._acted.clear()
        said = (await lab.refused(C + "/restart"))["detail"]
        assert "started by eve" in said and lab.state.can.hub(BUS) is hub, said
        await gone(got)
        assert lab.desk.in_use(B, "restart") is None, path

    async def job_gone(got) -> None:
        st, text = await lab.ui("eve", "DELETE", f"/api/can/buses/{BUS}/jobs/{got['id']}")
        assert st == 200, (st, text)
        await until(lambda: lab.state.can.jobs.get(got["id"]).finished, what="the job's end")
    await can("/jobs", {"kind": "generator", "params": {
        "duration_s": 100, "gap_ms": 1000}}, job_gone)

    async def capture_gone(got) -> None:
        st, text = await lab.ui("eve", "POST", f"/api/can/buses/{BUS}/captures/{got['id']}/stop")
        assert st == 200, (st, text)
        await until(lambda: lab.state.can.jobs.get(got["id"]).finished, what="the job's end")
    await can("/captures", {}, capture_gone)
    # (what only listens is in nobody's way but a restart's)
    sock, task = await lab.stream("eve")
    sock.put(stream.encode_control("periodic_add", frame={"id": "123", "data": "01"},
                                   period_ms=1000))
    await until(lambda: sock.events("reply"), what="the periodic frame")
    assert sock.events("reply")[0]["ok"], sock.events("reply")
    lab.fresh()
    said = (await lab.refused(C + "/restart"))["detail"]
    assert "started by eve" in said and "again and again" in said, said
    st, got, _h = await lab.call("free", "POST", C + "/send", {"frames": [{"id": "124"}]})
    assert st < 300, (st, got)
    sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
    await asyncio.wait_for(task, 10)
    assert lab.desk.in_use(B) is None
    print("a person's job on a line: nothing beside it, no restart, and who started what  OK")


async def test_waiting_restart(lab: People) -> None:
    """The restart waits for the lock another change has; what a person does then counts."""
    async def steps_in() -> None:
        lab.desk.person_acted(A, "eve", "took over")
        lab.desk.person_acted(B, "eve", "took over")

    async def keeps_off() -> None:
        await lab.desk.keep_off(A, 1, "eve")
        await lab.desk.keep_off(B, 1, "eve")

    async def pauses() -> None:
        await lab.desk.pause("eve")

    async def begins_a_job() -> None:
        # (over REST: not a person's click, which would end the restart's turn by itself)
        st, got, _h = await lab.call("ci", "POST", "/api/v1/console/run", {
            "mapping": MINE, "command": {"name": "Ping", "text": "p", "repeat_s": 60}})
        assert st == 202, (st, got)

    async def undo() -> None:
        await lab.stop_jobs()
        if lab.desk.paused:
            await lab.desk.resume("eve")
        for line in list(lab.desk.kept_off_lines()):
            await lab.desk.let_on(line, "eve")
        lab.fresh()
    for path, turn, does, codes in (
            (M, lambda: lab.state.supervisor._turn(MINE), steps_in, "taken_over"),
            (M, lambda: lab.state.supervisor._turn(MINE), keeps_off, "kept_off"),
            (M, lambda: lab.state.supervisor._turn(MINE), pauses, "paused"),
            (M, lambda: lab.state.supervisor._turn(MINE), begins_a_job, "in_use"),
            (C, lambda: lab.state.can._lock, steps_in, "taken_over"),
            (C, lambda: lab.state.can._lock, keeps_off, "kept_off"),
            (C, lambda: lab.state.can._lock, pauses, "paused")):
        await undo()
        opens, hub = lab.mine.opens, lab.state.can.hub(BUS)
        async with turn():
            call = asyncio.ensure_future(lab.call("free", "POST", path + "/restart"))
            await asyncio.sleep(0.15)
            assert not call.done(), call.result()
            await does()
        st, got, _h = await asyncio.wait_for(call, 10)
        assert st in (403, 409) and got["error"] == codes, (path, does.__name__, st, got)
        assert "nothing was sent" in got["detail"] and "sent" not in got, got
        await asyncio.sleep(0.05)
        assert (lab.mine.opens, lab.state.can.hub(BUS)) == (opens, hub), "it was restarted"
        last = [a for a in lab.desk.activity if a.result in ("done", "not_done")][-1]
        assert last.result == "not_done" and "nothing went out" in last.what, last
    await undo()
    assert (await lab.call("free", "POST", C + "/restart"))[0] == 200
    assert lab.state.can.hub(BUS) is not hub
    print("a restart that waited: not after a person took over, kept off, paused or began a "
          "job  OK")


async def test_viewer(lab: People) -> None:
    for user, ends in (("look", False), ("eve", True)):
        lab.fresh()
        lab.desk.reserve(lab.state.config.assistant_tokens[0], B, "", 0)
        sock, task = await lab.stream(user)
        sock.put(frame(b"\x01"))
        await until(lambda: sock.events("tx"), what="the frame's result")
        [tx] = sock.events("tx")
        assert (tx["result"] == "not-allowed") == (not ends), tx
        assert (lab.desk.reservation(B) is None) == ends, user
        sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 10)
    records = [r["detail"] for r in lab.state.read_audit() if r["action"] == "assistant_takeover"
               and r["detail"].startswith("Bench: ") and "send" in r["detail"]]
    assert records and all("sent" not in r for r in records), records
    assert records[-1] == "Bench: asked to send frames, from assistant-token:free", records
    print("a viewer's frames take the bus from nobody; an operator's do  OK")


async def test_revert(lab: People) -> None:
    lab.fresh()
    lab.desk.reserve(lab.state.config.assistant_tokens[0], A, "", 0)
    node = wire_id(lab.state.config.instance_id)
    path = "/api/cluster/mapping-revert"

    async def revert(mid: str):
        body = urllib.parse.urlencode({"mapping_id": mid, "_actor": "op1",
                                       "_actor_node": "edge2"}).encode()
        st, _h, text = await lab.app._call(
            "POST", path, None, {"Content-Type": "application/x-www-form-urlencoded",
                                 **signed_headers(KEY, "POST", "http://127.0.0.1:8080" + path,
                                                  body, to=node, sender="tester01")},
            "10.0.0.4", "127.0.0.1:8080", None, body)
        return st, json.loads(text)
    st, got = await revert(OTHER)
    assert st == 200 and lab.desk.reservation(A) is not None, (st, got)
    m = lab.state.config.get_mapping(MINE)
    async with lab.state.edit_config():
        m.notes = "changed live"
    st, got = await revert(MINE)
    assert st == 200 and got["ok"] and lab.desk.reservation(A) is None, (st, got)
    last = [r for r in lab.state.read_audit() if r["action"] == "assistant_takeover"][0]
    assert "put the mapping back to default" in last["detail"] and "op1" in last["user"], last
    print("a mapping put back to its default from another node: a person's action  OK")


async def test_desk_fails(lab: People) -> None:
    def broken(*_a, **_kw):
        raise RuntimeError("the desk is broken")
    logged: list[str] = []
    with mock.patch.object(lab.state, "log", logged.append), contextlib.ExitStack() as stack:
        lab.fresh()
        for name in ("person_acted", "stopping", "marks", "token_changed", "lines_changed"):
            stack.enter_context(mock.patch.object(Desk, name, broken))
        # what people do goes on
        await lab.app.console(MINE, lab.cookie("eve"), lab.mine, b"a", b"b", b"c")
        opens = lab.mine.opens
        st, text = await lab.ui("eve", "POST", f"/api/mappings/{MINE}/restart")
        assert st == 200, (st, text)
        await until(lambda: lab.mine.opens > opens, what="the restart")
        sock, task = await lab.stream("eve")
        sock.put(frame(b"\x02"))
        await until(lambda: sock.events("tx"), what="the frame's result")
        assert sock.events("tx")[0]["result"] == "sent", sock.events("tx")
        sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 10)
        for path in ("/api/status", "/api/can/table"):
            st, text = await lab.ui("eve", "GET", path)
            assert st == 200 and ("Board" in text or "Bench" in text), (path, st)
        async with lab.state.edit_config():
            lab.state.config.get_mapping(MINE).notes = "saved while it is broken"
        await lab.change("second", paused=True)
        assert next(t for t in lab.state.config.assistant_tokens if t.name == "second").paused
    said = [x for x in logged if "the desk failed" in x]
    assert said and "RuntimeError: the desk is broken" in said[0], logged[-5:]
    assert len(said) <= 6, ("a line for every key", said)
    await lab.change("second", paused=False)
    # an assistant's never does
    lab.fresh()
    for name in ("_may", "in_use", "_runs_there", "lost", "_client_wrote"):
        opens = lab.mine.opens
        for path, body in ((M + "/exchange", {"text": "ver", "timeout_s": 0.2}),
                           (M + "/restart", None), (M + "/lines", {"dtr": False}),
                           (C + "/send", {"frames": [{"id": "123"}]}), (C + "/restart", None)):
            if name == "lost" and path.endswith("/send"):   # (it waits for nothing in between)
                continue
            lab.fresh()
            hub = lab.state.can.hub(BUS)
            tx = hub.snapshot()["totals"]
            with mock.patch.object(Desk, name, broken), \
                    contextlib.suppress(RuntimeError, Refused):
                st, got, _h = await lab.call("free", "POST", path, body)
                assert st >= 400, (name, path, st, got)
            assert not lab.mine.heard and lab.mine.opens == opens, (name, path)
            assert lab.state.can.hub(BUS) is hub and hub.snapshot()["totals"] == tx, (name, path)
            assert lab.state.supervisor.get_runner(MINE).serial_instance.dtr, (name, path)
    lab.fresh()
    print("the desk fails: people go on, assistants don't  OK")


async def scenario(app: App) -> None:
    lab = People(app)
    await lab.mine.start()
    await lab.other.start()
    with mock.patch.object(serial_io, "open_serial", lab.open), \
            mock.patch.object(serial_link, "open_serial", lab.open, create=True):
        for m in app.state.config.mappings:
            await app.state.supervisor.apply_mapping(m)
        await app.state.can.apply(list(app.state.config.can_buses))
        await until(lambda: lab.mine.opens and lab.other.opens, what="the boards")
        try:
            await test_jobs(lab)
            await test_waiting_restart(lab)
            await test_viewer(lab)
            await test_revert(lab)
            await test_desk_fails(lab)
        finally:
            lab.desk.close()
            await app.state.supervisor.stop_all()
            await app.state.can.stop_all()
            for dev in (lab.mine, lab.other):
                with contextlib.suppress(Exception):
                    dev.server.close()


def main() -> None:
    config = {**CONFIG, "users": [*CONFIG["users"], {
        "username": "look", "password_hash": "x", "role": "viewer"}],
        "cluster": {"enabled": True, "key": KEY}}
    with App(config) as app:
        cfg = app.state.config
        assert len(cfg.assistant_tokens) == len(CONFIG["assistant_tokens"]), cfg.load_notes
        app.loop.run_until_complete(scenario(app))
    print("PASS: people first, on every way to a line")


if __name__ == "__main__":
    main()
