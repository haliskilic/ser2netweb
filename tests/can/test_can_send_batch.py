"""What becomes of the frames of POST /api/v1/can/buses/{id}/send (and its web UI twin
/api/can): the send's batch (ser2netweb/web/routes/can.py SendBatch, SendBatches; the hub's
TxResultSink in ser2netweb/can/hub.py).

  * the sink: the first result of each ref kept (a ref out of range, a second result
    ignored), the loop woken once when every frame has its result or the session closes,
    close() fills in the frames without one; nobody waits in a thread;
  * in this process: a REST frame's max_age_ms above 600000 is taken as 600000; a batch that
    ended is kept SEND_KEEP_S, at most SEND_BATCHES_MAX per bus (the oldest that ended goes
    first; with all of them running a new send works and its batch is null) — both
    constants patched;
  * a real server at 125 kbit/s ("lab" and "peer" acknowledge each other, "alone" has
    nobody on its bus): a bulk send answers after a second with its batch and done false,
    GET .../send/{batch} until done reports every frame (in the order sent, the summary adds
    up to the count, results=false leaves them out); ?wait=5 waits for them; a wait out of
    range is 400; DELETE drops the frames still queued (failed cancelled) and a second DELETE
    changes nothing; a viewer token 403, another operator 404, an admin 200 (the UI twin the
    same, an account sees its sends through its token too, texts in the page's language);
    a bus that stops ends its sends (failed session-closed); 40 sends on a bus nobody
    acknowledges hold no thread of the server's pool: the calls that need one still answer
    at once, also after the bus stopped.

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_send_batch.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import urllib.parse
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._can_server import (ADMIN_T, LAB, OP_T, P_OP, PEER, VIEW_T, Api, bus, config,
                               running, signed_in, until)
from tests._server import Browser, Server

from ser2netweb.can.hub import TxResultSink
from ser2netweb.can.sim import SimBus
from ser2netweb.web.routes import can as can_routes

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
        # a session that closes: done at once; close() fills the frames without a result
        sink = TxResultSink(loop, 2)
        sink.event("tx", {"ref": 1, "result": "sent", "seq": 1, "ts": 2, "hw": 3})
        sink.event("closed", {"reason": "stopped"})
        loop.run_until_complete(asyncio.wait_for(sink.done, 5))
        assert sink.closed == "stopped" and sink.complete
        assert sink.rows()[1] is None
        sink.close("failed", "session-closed")
        sink.event("tx", {"ref": 2, "result": "sent"})   # (after the close: not kept)
        assert sink.rows() == [("sent", "", 1, 2, 3), ("failed", "session-closed", 0, 0, 0)]
        # a value that fits no 64-bit slot is kept as 0
        sink = TxResultSink(loop, 1)
        sink.event("tx", {"ref": 1, "result": "sent", "seq": 1 << 70, "ts": None, "hw": -5})
        assert sink.rows() == [("sent", "", 0, 0, -5)], sink.rows()
        # more result codes than a byte numbers: the rest are failed with the code as error
        sink = TxResultSink(loop, 300)
        for i in range(300):
            sink.event("tx", {"ref": i + 1, "result": f"code-{i}"})
        rows = sink.rows()
        assert rows[253] == ("code-253", "", 0, 0, 0), rows[253]
        assert rows[254] == ("failed", "code-254", 0, 0, 0), rows[254]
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
        import json
        st, _h, text = self.app.call(method, f"/api/v1/can{path}", json_body=body,
                                     headers={"Authorization": f"Bearer {token}"})
        return st, json.loads(text) if text.strip() else None


def test_in_process() -> None:
    # a REST frame's max_age_ms: at most 600000 (0 is the bus's, as before)
    for given, taken in ((0xFFFFFFFF, 600_000), (600_001, 600_000), (600_000, 600_000),
                         (1000, 1000), (0, 0)):
        req, _ref = can_routes.send_request({"id": "123", "max_age_ms": given}, 1)
        assert req.max_age_ns == taken * 1_000_000, (given, req.max_age_ns)
    keep, most = can_routes.SEND_KEEP_S, can_routes.SEND_BATCHES_MAX
    lab = Lab()
    try:
        can_routes.SEND_BATCHES_MAX = 2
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
        hub = lab.state.can.hub(ALONE)
        assert sum(1 for s in hub.sessions() if s.kind == "api") == 3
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
    finally:
        can_routes.SEND_KEEP_S, can_routes.SEND_BATCHES_MAX = keep, most
        lab.close()
    print("in process: max_age_ms above 600000 taken as 600000; at most SEND_BATCHES_MAX "
          "per bus (the ended one goes first, with all running a send is not kept: batch "
          "null), kept SEND_KEEP_S after it ended; a stopped bus ends every send  OK")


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


def bulk(operator: Api, viewer: Api) -> None:
    st, ans = operator.post(f"/buses/{LAB}/send", {"frames": frames(N, 1001)})
    assert st == 200 and isinstance(ans["batch"], str) and ans["done"] is False, \
        (st, ans.get("summary"), ans.get("done"))
    assert sum(ans["summary"].values()) == N and ans["summary"].get("queued"), ans["summary"]
    assert [r["ref"] for r in ans["results"]] == list(range(1001, 1001 + N))
    out = settled(operator, LAB, ans["batch"])
    assert out["batch"] == ans["batch"] and out["id"] == LAB and out["finished"] >= \
        out["created"], {k: v for k, v in out.items() if k != "results"}
    assert out["summary"] == {"sent": N}, out["summary"]
    assert [r["ref"] for r in out["results"]] == list(range(1001, 1001 + N))
    seqs = [r["seq"] for r in out["results"]]
    assert all(s > 0 for s in seqs) and seqs == sorted(seqs), "sent in order, each echoed"
    echo = viewer.get(f"/buses/{LAB}/frames?after={seqs[-1] - 1}&limit=1")[1]["frames"][0]
    assert echo["seq"] == seqs[-1] and echo["ts"] == out["results"][-1]["ts"], echo
    st, short = operator.get(f"/buses/{LAB}/send/{ans['batch']}?results=false")
    assert st == 200 and "results" not in short and short["summary"] == {"sent": N}, short
    # ?wait=5: the answer waits for every frame (or the whole time on a slow machine)
    t0 = time.monotonic()
    st, ans = operator.post(f"/buses/{LAB}/send?wait=5", {"frames": frames(N)})
    took = time.monotonic() - t0
    assert st == 200 and (ans["done"] or took >= 4.9), (took, ans["summary"])
    if ans["done"]:
        assert ans["summary"] == {"sent": N}, ans["summary"]
    settled(operator, LAB, ans["batch"])
    st, ans = operator.post(f"/buses/{LAB}/send?wait=0", {"id": "123"})
    assert st == 200 and ans["results"][0]["result"] in ("queued", "sent"), ans
    for wait in ("-1", "30.5", "abc", "nan", "inf", ""):
        st, ans = operator.post(f"/buses/{LAB}/send?wait={urllib.parse.quote(wait)}",
                                {"id": "123"})
        assert st == 400 and ans["error"] == "invalid_parameter", (wait, st, ans)
    print(f"bulk: {N} frames answered after a second with batch and done false, GET until "
          "done: every frame sent, in order, the summary adds up; results=false; ?wait=5 "
          "waits; a wait out of range 400  OK")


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

    def one(i: int) -> None:
        answers.append(operator.post(f"/buses/{ALONE}/send", {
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
        st == 200 and s < 2.0 + (before if p == "/adapters" else 0) for p, st, s in took), \
        (before, took)
    # a flush ends them (every frame flushed: the adapter's queue too), as a stop would
    st, ans = operator.post(f"/buses/{ALONE}/flush")
    assert st == 200 and ans["flushed"] == 40, ans
    until(lambda: api_sessions(admin, ALONE) == 0, 10, "the sends to end with the flush")
    for _st, a in answers:
        st, ans = admin.get(f"/buses/{ALONE}/send/{a['batch']}")
        assert st == 200 and ans["state"] == "done" and ans["summary"] == {"flushed": 1}, ans
    assert operator.post(f"/buses/{ALONE}/stop")[0] == 200
    st, s = timed(operator, "/adapters")
    assert st == 200 and s < 2.0 + before, (before, s)
    print("a bus that stops ends its sends (failed session-closed); 40 sends nobody "
          "acknowledges: the adapter list and 9 identifier tables answer within 2 s; a "
          "flush ends them (flushed)  OK")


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
            bulk(operator, viewer)
            cancel_and_roles(srv, operator, viewer, admin)
            stopped_and_no_thread(operator, admin)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def main() -> None:
    test_sink()
    test_in_process()
    test_server()
    print("\nPASS: CAN send batches")


if __name__ == "__main__":
    main()
