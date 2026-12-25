"""What becomes of the frames of POST /api/v1/can/buses/{id}/send (and its web UI twin
/api/can): the send's batch (ser2netweb/web/routes/can.py SendBatch, SendBatches; the hub's
TxResultSink in ser2netweb/can/hub.py).

  * the sink: the first result of each ref kept (a ref out of range, a second result
    ignored), counted as it comes (the summary), the loop woken once when every frame has
    its result or the session closes, close() fills in the frames without one; nobody waits
    in a thread; result codes and error texts beyond 255 of each still kept;
  * in this process: a REST frame's max_age_ms above 600000 is taken as 600000; one sender
    keeps at most SEND_RUNNING_MAX running batches on a bus (others still get theirs); a
    batch ends on its own SEND_LINGER_S after its longest max_age (expired, failed
    session-closed, no session left; GET ?wait= waits for it); an ended batch's answer is
    built once for its waiters and polls; a session that fails to close
    still ends its batch; POST .../signals/send's wait ends when the bus stops; a batch that
    ended is kept SEND_KEEP_S, at most SEND_BATCHES_MAX
    per bus (the oldest that ended goes first; with all of them running a new send works
    and its batch is null) — the constants patched;
  * a real server at 125 kbit/s ("lab" and "peer" acknowledge each other, "alone" has
    nobody on its bus): a bulk send answers after a second with its batch and done false,
    GET .../send/{batch}?wait=30 answers once it is done and reports every frame (in the
    order sent, the summary adds up to the count, results=false leaves them out), polling it
    leaves no line in all.log (a wrong batch id does); ?wait=5 waits for them; a wait or
    results that is not one is 400; DELETE drops the frames still queued (failed
    cancelled) and a second DELETE changes nothing; a viewer token 403, another operator
    404, an admin 200 (the UI twin the same, an account sees its sends through its token
    too, texts in the page's language); a bus that stops ends its sends (failed
    session-closed); 40 sends on a bus nobody acknowledges hold no thread of the server's
    pool: the calls that need one still answer at once, also after the bus stopped.

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_send_batch.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import urllib.parse
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._can_db import DBC
from tests._can_server import (ADMIN_T, LAB, OP_T, P_OP, PEER, VIEW_T, Api, bus, config,
                               running, signed_in, until)
from tests._server import Browser, Server

from ser2netweb.can.hub import TxResultSink
from ser2netweb.can.sim import SimBus
from ser2netweb.web.routes import can as can_routes
from ser2netweb.web.routes import can_tools

ALONE = "alone0000001"   # a bus nobody acknowledges: what it sends stays in flight
N = 1500                 # frames of a bulk send: about 1.6 s at 125 kbit/s
# what a frame of a send ends with when its bus stops: still queued, or in the adapter
STOPPED = ("session-closed", "adapter-missing")


# ---------------------------------------------------------------------------- the sink
def test_sink() -> None:
    loop = asyncio.new_event_loop()
    try:
        sink = TxResultSink(loop, 3)
        assert not sink.complete and not sink.done.done()

        def results() -> None:   # (from a hub thread)
            sink.event("tx", {"ref": 2, "result": "sent", "seq": 7, "ts": 11, "hw": 0})
            sink.event("tx", {"ref": 2, "result": "expired"})       # a second one: ignored
            sink.event("tx", {"ref": 4, "result": "sent"})          # not of this call
            sink.event("tx", {"ref": "1", "result": "sent"})
            sink.event("lost", {"count": 1})
            sink.event("tx", {"ref": 1, "result": "failed", "error": "no-ack"})
            sink.frames([])
            sink.event("tx", {"ref": 3, "result": "id-not-allowed"})

        threading.Thread(target=results).start()
        loop.run_until_complete(asyncio.wait_for(sink.done, 5))
        assert sink.complete and sink.final == 3, sink.final
        assert sink.rows() == [("failed", "no-ack", 0, 0, 0), ("sent", "", 7, 11, 0),
                               ("id-not-allowed", "", 0, 0, 0)], sink.rows()
        assert sink.summary() == {"sent": 1, "failed": 1, "id-not-allowed": 1}, \
            sink.summary()
        # a session that closes: done at once; close() fills the frames without a result
        sink = TxResultSink(loop, 2)
        sink.event("tx", {"ref": 1, "result": "sent", "seq": 1, "ts": 2, "hw": 3})
        sink.event("closed", {"reason": "stopped"})
        loop.run_until_complete(asyncio.wait_for(sink.done, 5))
        assert sink.closed == "stopped" and sink.complete
        assert sink.rows()[1] is None and sink.summary() == {"sent": 1, "queued": 1}
        sink.close("failed", "session-closed")
        sink.event("tx", {"ref": 2, "result": "sent"})   # (after the close: not kept)
        assert sink.rows() == [("sent", "", 1, 2, 3), ("failed", "session-closed", 0, 0, 0)]
        assert sink.summary() == {"sent": 1, "failed": 1}, sink.summary()
        # a value that fits no 64-bit slot is kept as 0
        sink = TxResultSink(loop, 1)
        sink.event("tx", {"ref": 1, "result": "sent", "seq": 1 << 70, "ts": None, "hw": -5})
        assert sink.rows() == [("sent", "", 0, 0, -5)], sink.rows()
        # more result codes than a byte numbers: the rest are failed with the code as error;
        # more error texts: kept apart
        sink = TxResultSink(loop, 300)
        for i in range(300):
            sink.event("tx", {"ref": i + 1, "result": f"code-{i}", "error": f"why-{i}"})
        rows = sink.rows()
        assert rows[253] == ("code-253", "why-253", 0, 0, 0), rows[253]
        assert rows[254] == ("failed", "why-254", 0, 0, 0), rows[254]
        assert rows[299] == ("failed", "why-299", 0, 0, 0), rows[299]
        assert sink.summary()["failed"] == 46 and sum(sink.summary().values()) == 300
    finally:
        loop.close()
    # a loop that is closed: nobody waits any more, the hub's thread goes on
    loop = asyncio.new_event_loop()
    sink = TxResultSink(loop, 1)
    loop.close()
    sink.event("tx", {"ref": 1, "result": "sent"})
    assert sink.complete
    print("sink: the first result per ref, others ignored, done once all have one or the "
          "session closed, close() fills in the rest  OK")


# ---------------------------------------------------------------------------- in process
class Lab:
    """The web app in this process, the buses of tests/_can_server.py on a simulated bus of
    their own and "alone" on another one."""

    def __init__(self) -> None:
        self.channel = f"s2n-batch-{uuid.uuid4().hex[:8]}"
        cfg = config()
        for b in cfg["can_buses"]:
            b["adapter"]["channel"] = self.channel
        cfg["can_buses"].append(bus(ALONE, "alone", channel=self.channel + "-alone"))
        self.app = App(cfg)
        self.state = self.app.state
        self.run(self.state.can.start_all())
        self.until(lambda: all(self.state.can.status(b)["state"] == "running"
                               for b in (LAB, PEER, ALONE)), what="the buses running")

    def close(self) -> None:
        self.app.__exit__(None, None, None)
        SimBus.discard(self.channel)
        SimBus.discard(self.channel + "-alone")

    def run(self, coro):
        return self.app.loop.run_until_complete(coro)

    def until(self, predicate, timeout: float = 15.0, what: str = "") -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            self.run(asyncio.sleep(0.02))

    def api(self, method: str, path: str, body=None, token: str = OP_T):
        return self.run(self.acall(method, path, body, token))

    async def acall(self, method: str, path: str, body=None, token: str = OP_T):
        st, _h, text = await self.app._call(method, f"/api/v1/can{path}", None,
                                            {"Authorization": f"Bearer {token}"},
                                            "127.0.0.1", "127.0.0.1:8080", body)
        return st, json.loads(text) if text.strip() else None


def api_sessions_of(lab: Lab, bid: str) -> int:
    return sum(1 for s in lab.state.can.hub(bid).sessions() if s.kind == "api")


def owner_cap(lab: Lab) -> None:
    """One sender keeps at most SEND_RUNNING_MAX running batches on a bus; others still get
    theirs, and one that ended frees its place."""
    stuck = {"id": "124", "data": "02", "max_age_ms": 600_000}
    can_routes.SEND_RUNNING_MAX = 2
    mine = [lab.api("POST", f"/buses/{ALONE}/send?wait=0", stuck)[1]["batch"]
            for _ in range(3)]
    assert mine[0] and mine[1] and mine[2] is None, mine
    for token in (P_OP, ADMIN_T):   # (another operator, an admin)
        st, ans = lab.api("POST", f"/buses/{ALONE}/send?wait=0", stuck, token=token)
        assert st == 200 and ans["batch"], (token, ans)
    st, ans = lab.api("POST", f"/buses/{ALONE}/send?wait=0", {"id": "125", "fd": True})
    assert ans["batch"] is None, "still two running"
    assert lab.api("DELETE", f"/buses/{ALONE}/send/{mine[0]}")[0] == 200
    st, ans = lab.api("POST", f"/buses/{LAB}/send?wait=0", stuck)
    assert ans["batch"], "another bus's places are its own"
    st, ans = lab.api("POST", f"/buses/{ALONE}/flush")   # (the frames in the adapter go)
    assert st == 200, ans
    lab.until(lambda: api_sessions_of(lab, ALONE) == 0, what="the flushed sends to end")
    st, ans = lab.api("POST", f"/buses/{ALONE}/send?wait=0", {"id": "125", "fd": True})
    assert ans["batch"], "the ended ones no longer count"
    print("in process: one sender keeps at most SEND_RUNNING_MAX running batches per bus "
          "(others still get theirs, ended ones free their place)  OK")


def own_time(lab: Lab) -> None:
    """A batch ends on its own SEND_LINGER_S after its longest max_age: what expired is
    expired, what was still in the adapter failed session-closed, no session is left; GET
    ?wait= answers once it has ended."""
    can_routes.SEND_LINGER_S = 0.3
    frames = [{"id": f"{0x300 + i:X}", "data": "BB", "max_age_ms": 400} for i in range(8)]
    st, ans = lab.api("POST", f"/buses/{ALONE}/send?wait=0", {"frames": frames})
    assert st == 200 and ans["done"] is False and ans["batch"], ans
    t0 = time.monotonic()
    st, out = lab.api("GET", f"/buses/{ALONE}/send/{ans['batch']}?wait=10")
    took = time.monotonic() - t0
    assert st == 200 and out["state"] == "done" and took < 8, (took, out)
    ends = [(r["result"], r.get("error")) for r in out["results"]]
    assert set(ends) <= {("expired", None), ("failed", "session-closed")}, ends
    assert ("failed", "session-closed") in ends, "the frames in the adapter"
    assert sum(out["summary"].values()) == 8, out["summary"]
    assert api_sessions_of(lab, ALONE) == 0, "its session closed"
    lab.api("POST", f"/buses/{ALONE}/flush")
    # GET ?wait= on a batch that is done already, or with no wait: at once
    t0 = time.monotonic()
    assert lab.api("GET", f"/buses/{ALONE}/send/{ans['batch']}?wait=30")[1]["state"] == "done"
    assert time.monotonic() - t0 < 2
    print("in process: a batch ends on its own after its longest max_age and "
          "SEND_LINGER_S (expired, failed session-closed, no session left); GET ?wait= "
          "answers once it has ended  OK")


def built_once(lab: Lab) -> None:
    """An ended batch's answer is built once for every GET waiter and poll, and made again
    only after SEND_BODY_KEEP_S without one."""
    builds = []
    real = can_routes.SendBatch._rows

    def rows(self):
        builds.append(self.id)
        return real(self)

    can_routes.SendBatch._rows = rows   # type: ignore[method-assign]
    try:
        st, ans = lab.api("POST", f"/buses/{ALONE}/send?wait=0",
                          {"frames": [{"id": "2AA", "data": "01", "max_age_ms": 600_000}] * 6})
        assert st == 200 and ans["done"] is False, ans
        batch = ans["batch"]
        builds.clear()

        async def waiters_then_flush():
            waiting = [asyncio.ensure_future(lab.acall(
                "GET", f"/buses/{ALONE}/send/{batch}?wait=20")) for _ in range(5)]
            await asyncio.sleep(0.3)
            assert not any(w.done() for w in waiting), "they wait"
            await lab.acall("POST", f"/buses/{ALONE}/flush")
            return await asyncio.gather(*waiting)

        got = lab.run(waiters_then_flush())
        assert [a["state"] for _st, a in got] == ["done"] * 5, got
        assert all(a == got[0][1] and a["summary"] == {"flushed": 6} for _st, a in got), got
        for _ in range(3):
            assert lab.api("GET", f"/buses/{ALONE}/send/{batch}")[1] == got[0][1]
        assert builds == [batch], builds
        can_routes.SEND_BODY_KEEP_S = 0.2
        lab.api("GET", f"/buses/{ALONE}/send/{batch}")   # (kept 0.2 s from now on)
        lab.run(asyncio.sleep(0.4))
        assert lab.api("GET", f"/buses/{ALONE}/send/{batch}")[1] == got[0][1]
        assert builds == [batch, batch], builds
    finally:
        can_routes.SendBatch._rows = real   # type: ignore[method-assign]
    print("in process: an ended batch's answer is built once for 5 waiters and 3 polls, "
          "again after SEND_BODY_KEEP_S without one  OK")


def close_fails(lab: Lab) -> None:
    """A session that fails to close: the batch ends all the same, the call answers."""
    hub = lab.state.can.hub(ALONE)
    real = hub.close_session
    failing = [True]

    def close_session(s, reason=""):
        if failing and reason == "":
            failing.clear()
            raise RuntimeError("closing failed")
        return real(s, reason)

    seen: list = []   # (what the event loop's error log gets: the server logs it)
    hub.close_session = close_session
    lab.app.loop.set_exception_handler(lambda _loop, context: seen.append(context))
    try:
        st, ans = lab.api("POST", f"/buses/{ALONE}/send?wait=1", {"id": "123", "fd": True})
    finally:
        del hub.close_session
        lab.app.loop.set_exception_handler(None)
    assert st == 200 and ans["done"] is True, (st, ans)
    assert [str(c.get("exception")) for c in seen] == ["closing failed"], seen
    assert ans["summary"] == {"fd-on-classic-bus": 1} and not failing, ans
    st, ans = lab.api("GET", f"/buses/{ALONE}/send/{ans['batch']}")
    assert st == 200 and ans["state"] == "done", ans
    for s in hub.sessions():   # (the one that did not close)
        if s.kind == "api":
            hub.close_session(s)
    print("in process: a session that fails to close still ends its batch  OK")


def signals_stop(lab: Lab) -> None:
    """POST .../signals/send waits for its frame's echo on the event loop: a bus that stops
    ends the wait at once."""
    st, _h, text = lab.app.call("PUT", f"/api/v1/can/buses/{ALONE}/databases/body.dbc",
                                raw_body=DBC.encode(),
                                headers={"Authorization": f"Bearer {ADMIN_T}",
                                         "Content-Type": "application/octet-stream"})
    assert st == 201, (st, text)
    lab.api("POST", f"/buses/{ALONE}/flush")   # (nothing of before in the adapter)
    wait, can_tools.SEND_WAIT_S = can_tools.SEND_WAIT_S, 5.0

    async def send_and_stop():
        send = asyncio.ensure_future(lab.acall("POST", f"/buses/{ALONE}/signals/send",
                                               {"message": "Fast"}))
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        stop = await lab.acall("POST", f"/buses/{ALONE}/stop")
        return await send, stop, time.monotonic() - t0

    try:
        (st, ans), stop, took = lab.run(send_and_stop())
    finally:
        can_tools.SEND_WAIT_S = wait
    assert stop[0] == 200 and st == 200 and took < 3, (took, st, ans)
    # (nothing acknowledged it: still queued, or failed as the hub reports the adapter's
    # frames at the stop)
    assert ans["result"] in ("queued", "failed") and ans["message"] == "Fast", ans
    assert lab.api("POST", f"/buses/{ALONE}/start")[0] == 200
    lab.until(lambda: lab.state.can.status(ALONE)["state"] == "running", what="it runs")
    print("in process: POST .../signals/send waits on the event loop: a bus that stops "
          "ends its wait  OK")


def limits(lab: Lab) -> None:
    """At most SEND_BATCHES_MAX per bus, the oldest that ended goes first; with all of them
    running a new send is not kept; kept SEND_KEEP_S after it ended; a stopped bus ends
    every send."""
    can_routes.SEND_BATCHES_MAX = 2
    can_routes.batches_of(lab.state)._by_bus.clear()
    st, done = lab.api("POST", f"/buses/{ALONE}/send?wait=5", {"id": "123", "fd": True})
    assert st == 200 and done["done"] is True and done["batch"], done
    assert done["summary"] == {"fd-on-classic-bus": 1}, done
    st, other = lab.api("POST", f"/buses/{LAB}/send?wait=5", {"id": "123", "data": "01"})
    assert st == 200 and other["done"] is True and other["summary"] == {"sent": 1}, other
    # an ended batch and a running one fill the two places; a third send pushes the
    # ended one out; a fourth, with both places running, works and is not kept
    stuck = {"id": "124", "data": "02", "max_age_ms": 600_000}
    st, run1 = lab.api("POST", f"/buses/{ALONE}/send?wait=0", stuck)
    assert st == 200 and run1["done"] is False and run1["batch"], run1
    st, run2 = lab.api("POST", f"/buses/{ALONE}/send?wait=0", stuck)
    assert st == 200 and run2["batch"], run2
    assert lab.api("GET", f"/buses/{ALONE}/send/{done['batch']}")[0] == 404, \
        "the ended batch went first"
    assert lab.api("GET", f"/buses/{LAB}/send/{other['batch']}")[0] == 200, \
        "another bus's places are its own"
    st, run3 = lab.api("POST", f"/buses/{ALONE}/send?wait=0", stuck)
    assert st == 200 and run3["batch"] is None and run3["summary"] == {"queued": 1}, run3
    st, ans = lab.api("GET", f"/buses/{ALONE}/send/{run1['batch']}?results=false")
    assert st == 200 and ans["state"] == "running" and "results" not in ans, ans
    assert ans["summary"] == {"queued": 1} and ans["finished"] is None, ans
    # a bus that stops ends them all, the one not kept too (its frame was in the
    # adapter: failed as the hub reports it then, adapter-missing, or session-closed)
    assert api_sessions_of(lab, ALONE) == 3
    hub = lab.state.can.hub(ALONE)
    assert lab.api("POST", f"/buses/{ALONE}/stop")[0] == 200
    assert not any(s.kind == "api" for s in hub.sessions())
    for batch in (run1["batch"], run2["batch"]):
        st, ans = lab.api("GET", f"/buses/{ALONE}/send/{batch}")
        assert st == 200 and ans["state"] == "done" and ans["finished"], ans
        assert ans["results"][0]["result"] == "failed" and ans["results"][0]["error"] in \
            STOPPED, ans
    # kept SEND_KEEP_S after it ended
    can_routes.SEND_KEEP_S = 0.3
    lab.run(asyncio.sleep(0.5))
    assert lab.api("GET", f"/buses/{ALONE}/send/{run1['batch']}")[0] == 404
    assert lab.api("GET", f"/buses/{LAB}/send/{other['batch']}")[0] == 404
    assert not can_routes.batches_of(lab.state)._by_bus, "every ended batch pruned"
    print("in process: at most SEND_BATCHES_MAX per bus (the ended one goes first, with all "
          "running a send is not kept: batch null), kept SEND_KEEP_S after it ended; a "
          "stopped bus ends every send  OK")


def test_in_process() -> None:
    # a REST frame's max_age_ms: at most 600000 (0 is the bus's, as before)
    for given, taken in ((0xFFFFFFFF, 600_000), (600_001, 600_000), (600_000, 600_000),
                         (1000, 1000), (0, 0)):
        req, _ref = can_routes.send_request({"id": "123", "max_age_ms": given}, 1)
        assert req.max_age_ns == taken * 1_000_000, (given, req.max_age_ns)
    saved = (can_routes.SEND_KEEP_S, can_routes.SEND_BATCHES_MAX, can_routes.SEND_RUNNING_MAX,
             can_routes.SEND_LINGER_S, can_routes.SEND_BODY_KEEP_S)
    lab = Lab()
    try:
        for part in (owner_cap, own_time, built_once, close_fails, signals_stop, limits):
            try:
                part(lab)
            finally:
                (can_routes.SEND_KEEP_S, can_routes.SEND_BATCHES_MAX,
                 can_routes.SEND_RUNNING_MAX, can_routes.SEND_LINGER_S,
                 can_routes.SEND_BODY_KEEP_S) = saved
    finally:
        lab.close()
    print("in process: max_age_ms above 600000 taken as 600000  OK")


# ---------------------------------------------------------------------------- a real server
def frames(n: int, first_ref: int = 1, **extra) -> list[dict]:
    return [{"id": f"{0x100 + i % 0x500:X}", "data": f"{i % 256:02X}" * 8,
             "ref": first_ref + i, "max_age_ms": 60_000, **extra} for i in range(n)]


def settled(api: Api, bid: str, batch: str, timeout: float = 60.0) -> dict:
    """GET .../send/{batch} until it is done."""
    out: dict = {}

    def done() -> bool:
        st, ans = api.get(f"/buses/{bid}/send/{batch}")
        assert st == 200, (st, ans)
        out.update(ans)
        return ans["state"] == "done"

    until(done, timeout, f"batch {batch} done")
    return out


def timed(api: Api, path: str) -> tuple[int, float]:
    t0 = time.monotonic()
    st, _ = api.get(path)
    return st, time.monotonic() - t0


def all_log(srv: Server) -> str:
    try:
        with open(os.path.join(srv.data, "all.log"), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def bulk(srv: Server, operator: Api, viewer: Api) -> None:
    st, ans = operator.post(f"/buses/{LAB}/send", {"frames": frames(N, 1001)})
    assert st == 200 and isinstance(ans["batch"], str) and ans["done"] is False, \
        (st, ans.get("summary"), ans.get("done"))
    assert sum(ans["summary"].values()) == N and ans["summary"].get("queued"), ans["summary"]
    assert [r["ref"] for r in ans["results"]] == list(range(1001, 1001 + N))
    batch = ans["batch"]
    st, out = operator.get(f"/buses/{LAB}/send/{batch}?wait=30")   # (answers once done)
    assert st == 200 and out["state"] == "done", (st, out.get("state"), out.get("summary"))
    assert out["batch"] == batch and out["id"] == LAB and out["finished"] >= \
        out["created"], {k: v for k, v in out.items() if k != "results"}
    assert out["summary"] == {"sent": N}, out["summary"]
    assert [r["ref"] for r in out["results"]] == list(range(1001, 1001 + N))
    seqs = [r["seq"] for r in out["results"]]
    assert all(s > 0 for s in seqs) and seqs == sorted(seqs), "sent in order, each echoed"
    echo = viewer.get(f"/buses/{LAB}/frames?after={seqs[-1] - 1}&limit=1")[1]["frames"][0]
    assert echo["seq"] == seqs[-1] and echo["ts"] == out["results"][-1]["ts"], echo
    for results in ("false", "FALSE", "0"):
        st, short = operator.get(f"/buses/{LAB}/send/{batch}?results={results}")
        assert st == 200 and "results" not in short and short["summary"] == {"sent": N}, short
    for results in ("True", "1"):
        st, full = operator.get(f"/buses/{LAB}/send/{batch}?results={results}")
        assert st == 200 and len(full["results"]) == N, results
    # ?wait=5: the answer waits for every frame (or the whole time on a slow machine)
    t0 = time.monotonic()
    st, ans = operator.post(f"/buses/{LAB}/send?wait=5", {"frames": frames(N)})
    took = time.monotonic() - t0
    assert st == 200 and (ans["done"] or took >= 4.9), (took, ans["summary"])
    if ans["done"]:
        assert ans["summary"] == {"sent": N}, ans["summary"]
    settled(operator, LAB, ans["batch"])   # (polled)
    st, ans = operator.post(f"/buses/{LAB}/send?wait=0", {"id": "123"})
    assert st == 200 and ans["results"][0]["result"] in ("queued", "sent"), ans
    for wait in ("-1", "-0", "30.5", "abc", "nan", "inf", "", " 1", "1_0", "1e1", "0x1",
                 ".5", "5.", "\uff11", "\u0661"):
        q = urllib.parse.quote(wait)
        st, ans = operator.post(f"/buses/{LAB}/send?wait={q}", {"id": "123"})
        assert st == 400 and ans["error"] == "invalid_parameter", (wait, st, ans)
        st, ans = operator.get(f"/buses/{LAB}/send/{batch}?wait={q}")
        assert st == 400 and ans["error"] == "invalid_parameter", (wait, st, ans)
    for results in ("no", "off", "yes", "", " 0"):
        st, ans = operator.get(f"/buses/{LAB}/send/{batch}?results={urllib.parse.quote(results)}")
        assert st == 400 and ans["error"] == "invalid_parameter", (results, st, ans)
    # polling a batch leaves no line in all.log; a batch id that is none does
    assert operator.get(f"/buses/{LAB}/send/nosuchbatch")[0] == 404
    until(lambda: "/send/nosuchbatch -> 404" in all_log(srv), 10, "the 404's log line")
    assert f"/send/{batch} -> 200" not in all_log(srv), "a poll was logged"
    print(f"bulk: {N} frames answered after a second with batch and done false, GET "
          "?wait=30 once done: every frame sent, in order, the summary adds up; "
          "results=false/0; ?wait=5 waits; a wait or results that is none 400; polls not "
          "in all.log, a wrong id is  OK")


def cancel_and_roles(srv: Server, operator: Api, viewer: Api, admin: Api) -> None:
    base = srv.base
    st, ans = operator.post(f"/buses/{LAB}/send?wait=0", {"frames": frames(N)})
    assert st == 200 and ans["done"] is False, ans["summary"]
    batch = ans["batch"]
    st, out = operator.delete(f"/buses/{LAB}/send/{batch}")
    assert st == 200 and out["state"] == "done", (st, out.get("summary"))
    summary = out["summary"]
    assert sum(summary.values()) == N and summary.get("failed") and "queued" not in summary, \
        summary
    cancelled = [r for r in out["results"] if r["result"] == "failed"]
    assert all(r["error"] == "cancelled" for r in cancelled), cancelled[:3]
    assert {r["result"] for r in out["results"]} <= {"sent", "failed"}, summary
    assert operator.delete(f"/buses/{LAB}/send/{batch}")[1]["summary"] == summary, \
        "a second DELETE changes nothing"
    assert operator.get(f"/buses/{LAB}/send/{batch}")[1]["summary"] == summary
    # who sees it: its sender and admins; a viewer may not ask, another operator gets 404
    for method in ("get", "delete"):
        st, ans = getattr(viewer, method)(f"/buses/{LAB}/send/{batch}")
        assert st == 403 and ans["error"] == "forbidden", (method, st, ans)
        st, ans = getattr(Api(base, P_OP), method)(f"/buses/{LAB}/send/{batch}")
        assert st == 404 and ans["error"] == "not_found", (method, st, ans)
    st, ans = admin.get(f"/buses/{LAB}/send/{batch}")
    assert st == 200 and ans["summary"] == summary, (st, ans)
    assert operator.get(f"/buses/{PEER}/send/{batch}")[0] == 404, "another bus's"
    assert operator.get(f"/buses/nosuchbus/send/{batch}")[0] == 404
    # the web UI twin: an account's sends, through its session and its token
    op = Api(base, browser=signed_in(base, "op"))
    st, ans = op.post(f"/buses/{LAB}/send", {"id": "123", "data": "0A"})
    assert st == 200 and ans["batch"], ans
    mine = ans["batch"]
    assert op.get(f"/buses/{LAB}/send/{mine}")[0] == 200
    assert Api(base, P_OP).get(f"/buses/{LAB}/send/{mine}")[0] == 200, "the account's token"
    assert operator.get(f"/buses/{LAB}/send/{mine}")[0] == 404, "another token"
    st, ans = Api(base, browser=signed_in(base, "op2")).get(f"/buses/{LAB}/send/{mine}")
    assert st == 404, (st, ans)
    st, ans = Api(base, browser=signed_in(base, "view")).get(f"/buses/{LAB}/send/{mine}")
    assert st == 403, (st, ans)
    assert Api(base, browser=signed_in(base, "admin")).get(
        f"/buses/{LAB}/send/{mine}")[0] == 200
    st, ans = op.delete(f"/buses/{LAB}/send/{mine}", csrf=False)
    assert st == 403 and "CSRF" in ans, (st, ans)
    tr = Browser(base)
    tr.get("/lang/tr")
    tr.login("op", "can-e2e-pass-1")
    st, ans = Api(base, browser=tr).get(f"/buses/{LAB}/send/nosuchbatch")
    assert st == 404 and ans["detail"] == ("Böyle bir gönderim yok (biten bir gönderim 10 "
                                           "dakika saklanır)."), ans
    st, ans = Api(base, browser=tr).post(f"/buses/{LAB}/send?wait=31", {"id": "123"})
    assert st == 400 and ans["detail"] == "wait 0 ile 30 saniye arasında olmalı.", ans
    st, ans = operator.get(f"/buses/{LAB}/send/nosuchbatch")
    assert st == 404 and "batch" in ans["detail"], "the REST API stays English"
    # the web UI's polls of a batch leave no line in all.log either (a wrong id does)
    until(lambda: f"GET /api/can/buses/{LAB}/send/nosuchbatch -> 404" in all_log(srv), 10,
          "the UI's 404 line")
    assert f"GET /api/can/buses/{LAB}/send/{mine} -> 200" not in all_log(srv), "a UI poll"
    print("DELETE: the frames still queued failed cancelled, a second one changes nothing; "
          "a viewer 403, another operator 404, an admin 200; the web UI twin by account, "
          "CSRF, texts in the page's language  OK")


def api_sessions(api: Api, bid: str) -> int:
    st, snap = api.get(f"/buses/{bid}/status")
    return sum(1 for s in snap.get("sessions") or [] if s["kind"] == "api") if st == 200 else -1


def stopped_and_no_thread(operator: Api, admin: Api) -> None:
    # a bus that stops ends its sends: what was still queued is failed session-closed (the
    # frames in the adapter, 4 at most: as the hub reports them)
    st, ans = operator.post(f"/buses/{ALONE}/send?wait=0",
                            {"frames": [dict(f, max_age_ms=600_000) for f in frames(6)]})
    assert st == 200 and ans["summary"] == {"queued": 6}, ans
    batch = ans["batch"]
    st, ans = operator.get(f"/buses/{ALONE}/send/{batch}")
    assert st == 200 and ans["state"] == "running", ans
    assert operator.post(f"/buses/{ALONE}/stop")[0] == 200
    st, ans = operator.get(f"/buses/{ALONE}/send/{batch}")
    assert st == 200 and ans["state"] == "done", ans
    ends = [(r["result"], r.get("error")) for r in ans["results"]]
    assert all(res == "failed" and error in STOPPED for res, error in ends), ends
    assert ends[-2:] == [("failed", "session-closed")] * 2, ends
    assert operator.post(f"/buses/{ALONE}/start")[0] == 200
    running(operator, ALONE)
    # 40 sends of one frame that nobody acknowledges (it may wait 10 minutes): their waits
    # hold no thread of the server's pool, the calls that need one answer at once (the
    # adapter list as fast as before them: it asks the system, which takes its time on some)
    before = max(timed(operator, "/adapters")[1] for _ in range(2))
    answers: list = []

    def one(i: int) -> None:   # (20 by each of two operators)
        sender = operator if i % 2 else Api(operator.base, P_OP)
        answers.append(sender.post(f"/buses/{ALONE}/send", {
            "id": f"{0x100 + i:X}", "data": "00", "max_age_ms": 600_000}))

    threads = [threading.Thread(target=one, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(answers) == 40 and all(st == 200 and a["done"] is False and
                                      a["summary"] == {"queued": 1} for st, a in answers), \
        answers[:2]
    assert api_sessions(operator, ALONE) == 40, "every send waits for its frame"
    # (each operator's first 16 are kept, the 4 more of each are not: batch null)
    kept = [a["batch"] for _st, a in answers if a["batch"]]
    assert len(kept) == 2 * can_routes.SEND_RUNNING_MAX == 32, len(kept)
    took: list = []

    def call(path: str) -> None:
        took.append((path, *timed(operator, path)))

    paths = ["/adapters", *[f"/buses/{b}/ids" for b in (ALONE, LAB, PEER)] * 3]
    calls = [threading.Thread(target=call, args=(p,)) for p in paths]
    for t in calls:
        t.start()
    for t in calls:
        t.join(30)
    assert len(took) == len(paths) and all(
        st == 200 and s < 5.0 + (before if p == "/adapters" else 0) for p, st, s in took), \
        (before, took)
    # a flush ends them (every frame flushed: the adapter's queue too), as a stop would
    st, ans = operator.post(f"/buses/{ALONE}/flush")
    assert st == 200 and ans["flushed"] == 40, ans
    until(lambda: api_sessions(admin, ALONE) == 0, 10, "the sends to end with the flush")
    for batch in kept:
        st, ans = admin.get(f"/buses/{ALONE}/send/{batch}")
        assert st == 200 and ans["state"] == "done" and ans["summary"] == {"flushed": 1}, ans
    assert operator.post(f"/buses/{ALONE}/stop")[0] == 200
    st, s = timed(operator, "/adapters")
    assert st == 200 and s < 5.0 + before, (before, s)
    print("a bus that stops ends its sends (failed session-closed); 40 sends nobody "
          "acknowledges (16 of each sender kept): the adapter list and 9 identifier tables "
          "answer within 5 s; a flush ends them (flushed)  OK")


def test_server() -> None:
    cfg = config()
    for b in cfg["can_buses"]:
        b["tx"]["session_queue"] = 5000
    cfg["can_buses"].append(bus(ALONE, "alone", channel="s2n-e2e-alone"))
    with Server(cfg) as srv:
        try:
            viewer, operator, admin = (Api(srv.base, t) for t in (VIEW_T, OP_T, ADMIN_T))
            for bid in (LAB, PEER, ALONE):
                running(admin, bid)
            bulk(srv, operator, viewer)
            cancel_and_roles(srv, operator, viewer, admin)
            stopped_and_no_thread(operator, admin)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def test_described() -> None:
    from ser2netweb.web.api import API_FEATURES, API_VERSION, openapi_spec
    spec = openapi_spec(None)
    assert API_VERSION == "1.13.0" and "can-send-batch" in API_FEATURES, API_VERSION
    assert "`can-send-batch` (1.13.0)" in spec["paths"]["/info"]["get"]["description"]
    print("openapi.json: /info describes can-send-batch (1.13.0)  OK")


def main() -> None:
    test_described()
    test_sink()
    test_in_process()
    test_server()
    print("\nPASS: CAN send batches")


if __name__ == "__main__":
    main()
