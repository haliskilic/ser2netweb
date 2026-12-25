"""What the CAN calls (/api/v1/can and its web UI twin /api/can, ser2netweb/web/routes/can*.py)
and the CAN stream do at the edges of what they hold and answer, in this process on the
simulated buses of tests/can/test_can_routes_edges.py's Lab:

  * GET /bittiming is computed off the event loop, one question at a time;
  * GET .../pcap gives its stream place back when its body never starts (413 for the
    request's own body); HEAD .../pcap ends at once and takes no place and no session;
  * a JSON body of POST .../replays has the 2 MB limit of the other JSON calls (413, with
    and without a Content-Length); a log file as the body keeps its own;
  * the stream lets a session in beside another scheme's Authorization header (Basic, from
    a reverse proxy) and still takes any Bearer header, an empty one too, for a token; a
    session's cross-site check still holds; one stream has at most PERIODIC_MAX periodic
    frames (too-many), a removed one makes room;
  * GET .../frames with a number of before the bus started anew gives the ring from its
    start and the `next` of the new count;
  * POST .../signals/send whose frame is still queued after its wait answers queued, and
    the frame does go out;
  * a token among a bus's python-can arguments is masked in every answer, kept when sent
    back masked, dropped where nothing is stored; {"mqtt": null} removes the section's
    secrets too;
  * restart in the web UI names why the bus can't run, as the REST API does; stop of a bus
    that is on without running says changed;
  * the Transmit tab's text of a refused frame says its reason once (can.js, with node).

Calls the web app in this process (no socket). Run: python3 tests/can/test_can_routes_bounds.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC
from tests._can_server import ADMIN_T, LAB, OFF, OP_T, QUIET, VIEW_T
from tests.can.test_can_pages import node_run
from tests.can.test_can_routes_edges import Lab
from tests.can.test_can_stream_edges import Sock, control, opened, scope, until

from ser2netweb.can import bittiming
from ser2netweb.can.config import PERIODIC_MAX
from ser2netweb.config import REDACTED
from ser2netweb.web.routes import can as can_routes
from ser2netweb.web.routes import can_record, can_stream


async def ask(lab: Lab, method: str, path: str, *, token: str = VIEW_T, body: bytes = b"",
              length: int | None = None, ctype: str = "", hold: float = 0.0) -> tuple[int, bytes]:
    """One call under /api/v1/can: (status, body). `length`: a Content-Length (none: a
    chunked body); the client goes away `hold` seconds after its request."""
    headers = [(b"host", b"127.0.0.1:8080"), (b"authorization", f"Bearer {token}".encode())]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    if ctype:
        headers.append((b"content-type", ctype.encode()))
    raw = f"/api/v1/can{path}"
    sent, out = [False], {"status": 0, "body": b""}

    async def receive() -> dict:
        if not sent[0]:
            sent[0] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(hold)
        return {"type": "http.disconnect"}

    async def send(m: dict) -> None:
        if m["type"] == "http.response.start":
            out["status"] = m["status"]
        elif m["type"] == "http.response.body":
            out["body"] += m.get("body", b"")

    # (spec 2.3, as uvicorn's: the answer watches for the client that goes away)
    call = lab.app.app(
        {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
         "http_version": "1.1", "method": method, "scheme": "http", "path": raw,
         "raw_path": raw.encode(), "query_string": b"", "root_path": "", "headers": headers,
         "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}, receive, send)
    try:
        await asyncio.wait_for(call, 20)
    except Exception:
        if out["status"] != 413:   # (sent in a stream's place, whose task group then fails)
            raise
    return out["status"], out["body"]


def test_bittiming_off_loop(lab: Lab) -> None:
    real, me = bittiming.calculate, threading.get_ident()
    threads: list[int] = []
    running, most = [0], [0]
    go, mutex = threading.Event(), threading.Lock()

    def slow(*a, **kw):
        with mutex:
            threads.append(threading.get_ident())
            running[0] += 1
            most[0] = max(most[0], running[0])
        go.wait(10 if threading.get_ident() != me else 0)
        with mutex:
            running[0] -= 1
        return real(*a, **kw)

    async def run() -> list:
        q = {"Authorization": f"Bearer {VIEW_T}"}
        asked = [asyncio.ensure_future(lab.app._call(
            "GET", f"/api/v1/can/bittiming?controller=mcp2515&bitrate={rate}", None, q,
            "127.0.0.1", "127.0.0.1:8080")) for rate in (125000, 250000, 500000)]
        try:
            await until(lambda: threads, what="the first calculation")
            await asyncio.sleep(0.1)
        finally:
            go.set()
        return await asyncio.gather(*asked)

    bittiming.calculate = slow
    try:
        answers = lab.run(run())
    finally:
        bittiming.calculate = real
    assert me not in threads, "calculated on the event loop"
    assert most[0] == 1, f"{most[0]} calculations at a time"
    assert [st for st, _h, _b in answers] == [200] * 3, answers
    assert [json.loads(b)["bitrate"] for _s, _h, b in answers] == [125000, 250000, 500000]
    st, ans = lab.api("GET", "/bittiming?controller=mcp2515&bitrate=0.5")
    assert st == 400 and ans["error"] == "invalid_parameter", (st, ans)
    print("GET /bittiming: computed off the event loop, one at a time  OK")


def test_pcap_places(lab: Lab) -> None:
    places = can_stream.PCAP_STREAMS._open

    def sessions() -> list:
        return [s for s in lab.hub().snapshot()["sessions"] if s["kind"] == "pcap"]

    path = f"/buses/{LAB}/pcap"
    for _ in range(5):
        st, _b = lab.run(ask(lab, "GET", path, length=3 << 20))
        assert st == 413, st
        assert not places, f"places kept: {dict(places)}"
    for _ in range(2):
        st, body = lab.run(ask(lab, "GET", path, hold=0.2))
        assert st == 200 and body[:4] == b"\x0a\x0d\x0d\x0a", (st, body[:80])
        assert not places, f"places kept: {dict(places)}"
        lab.until(lambda: not sessions(), what="the stream's session to end")

    async def head() -> tuple[int, bytes, int]:
        # (the client stays: the answer must end by itself)
        task = asyncio.ensure_future(ask(lab, "HEAD", path, hold=15))
        done, _p = await asyncio.wait({task}, timeout=5)
        held = len(sessions())
        if not done:
            task.cancel()
            await asyncio.wait({task})
            return 0, b"", held
        return *task.result(), held

    st, body, held = lab.run(head())
    assert st == 200, "HEAD .../pcap does not end"
    assert body == b"" and not held and not places, (body[:20], held, dict(places))
    print("GET .../pcap: its place given back whatever ends it; HEAD ends at once  OK")


def test_replay_json_limit(lab: Lab) -> None:
    big = b'{"file": "x.log", "ids": [' + b"1," * (3 << 19) + b"1]}"
    path = f"/buses/{LAB}/replays"
    for length in (len(big), None):
        st, body = lab.run(ask(lab, "POST", path, token=OP_T, body=big, length=length,
                               ctype="application/json"))
        assert st == 413, (st, body[:100], length)
    st, body = lab.run(ask(lab, "POST", path, token=OP_T, body=b'{"file": "none.log"}',
                           ctype="application/json"))
    assert st == 404, (st, body)
    st, body = lab.run(ask(lab, "POST", path, token=OP_T, body=b"{file",
                           ctype="application/json"))
    assert st == 400 and b"invalid_json" in body, (st, body)
    # a log file of the same size is taken
    line = b"(1.000000) can0 123#01\n"
    log = line * ((3 << 20) // len(line))
    assert len(log) < can_record.REPLAY_UPLOAD_MAX
    st, ans = lab.api("POST", f"{path}?name=big.log&speed=1000", raw=log,
                      content_type="application/octet-stream")
    assert st == 201, (st, ans)
    st, _a = lab.api("DELETE", f"/buses/{LAB}/jobs/{ans['id']}")
    assert st == 200, st
    lab.until(lambda: lab.api("GET", f"/buses/{LAB}/jobs/{ans['id']}")[1]["state"]
              not in ("starting", "running"), what="the replay to end")
    print("POST .../replays: a JSON body over 2 MB 413, a log file of 3 MB taken  OK")


def test_stream_authorization(lab: Lab) -> None:
    async def first(authorization: bytes, *extra) -> tuple:
        sc = scope(LAB, token=None, cookie=cookie)
        sc["headers"] += [(b"authorization", authorization), *extra]
        sock = Sock()
        task = asyncio.ensure_future(lab.app.app(sc, sock.receive, sock.send))
        await until(lambda: sock.first is not None, what="an answer")
        sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(task, 10)
        return sock.first["type"], sock.first.get("status")

    cookie = lab.cookie("op")
    basic = b"Basic bGFiOnNlY3JldA=="
    assert lab.run(first(basic))[0] == "websocket.accept", "refused beside a Basic header"
    # still: a page of another site, any Bearer header
    assert lab.run(first(basic, (b"origin", b"http://elsewhere.example")))[1] == 403
    for given in (b"Bearer wrong", b"bearer ", b"Bearer"):
        assert lab.run(first(given))[1] == 401, given
    cookie = None
    assert lab.run(first(basic))[1] == 401
    print("stream: a session beside a Basic header is let in, a Bearer one is a token  OK")


def test_periodic_limit(lab: Lab) -> None:
    async def run() -> None:
        sock, task = await opened(lab)
        try:
            frame, jobs = {"id": "123", "data": "01"}, []
            for _ in range(PERIODIC_MAX):
                r = await control(sock, "periodic_add", frame=frame, period_ms=3_600_000)
                assert r["ok"], r
                jobs.append(r["job"])
            r = await control(sock, "periodic_add", frame=frame, period_ms=3_600_000)
            assert not r["ok"] and r["error"] == "too-many", r
            assert (await control(sock, "periodic_remove", job=jobs[0]))["ok"]
            r = await control(sock, "periodic_add", frame=frame, period_ms=3_600_000)
            assert r["ok"], r
        finally:
            sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, 10)

    lab.run(run())
    print(f"stream: at most {PERIODIC_MAX} periodic frames, too-many beyond  OK")


def test_frames_after_restart(lab: Lab) -> None:
    def send(n: int) -> None:
        st, ans = lab.api("POST", f"/buses/{LAB}/send?wait=10",
                          [{"id": "123", "data": "01"}] * n)
        assert st == 200 and ans["summary"] == {"sent": n}, (st, ans.get("summary"))

    def poll(after: int) -> dict:
        st, ans = lab.api("GET", f"/buses/{LAB}/frames?after={after}")
        assert st == 200, (st, ans)
        return ans

    send(30)
    old = poll(0)["next"]
    assert old >= 30 and poll(old)["frames"] == [], old
    assert lab.api("POST", f"/buses/{LAB}/restart")[0] == 200
    lab.until(lambda: lab.state.can.status(LAB)["state"] == "running", what="lab again")
    got = poll(old)    # (nothing on the bus yet: the new count's start)
    assert got["frames"] == [] and got["next"] == 0, got["next"]
    send(10)
    got = poll(old)
    assert [f["seq"] for f in got["frames"]] == list(range(1, 11)), len(got["frames"])
    assert got["last_seq"] == got["next"] == 10 and got["missed"] == 0, got["next"]
    assert poll(10)["frames"] == [] and poll(10)["next"] == 10
    print("GET .../frames: a number of before a restart gives the new count's frames  OK")


def test_signal_send_goes_out(lab: Lab) -> None:
    st, _h, text = lab.app.call("PUT", f"/api/v1/can/buses/{LAB}/databases/body.dbc",
                                raw_body=DBC.encode(), headers={
                                    "Authorization": f"Bearer {ADMIN_T}",
                                    "Content-Type": "application/octet-stream"})
    assert st in (200, 201), (st, text[:200])
    hub = lab.hub()
    hub.sched.pause("test")
    try:
        st, ans = lab.api("POST", f"/buses/{LAB}/signals/send", {"message": "Fast"})
        assert st == 200 and ans["result"] == "queued", (st, ans)
        assert hub.sched.snapshot()["queued"] == 1, "answered queued, but dropped"
    finally:
        hub.sched.resume("test")
    lab.until(lambda: any(f["id"] == ans["can_id"] for f in lab.api(
        "GET", f"/buses/{LAB}/frames")[1]["frames"]), what="the queued frame on the bus")
    lab.until(lambda: not [s for s in hub.snapshot()["sessions"] if s["kind"] == "api"],
              what="the send's session to end")
    st, ans = lab.api("POST", f"/buses/{LAB}/signals/send", {"message": "Fast"})
    assert st == 200 and ans["result"] == "sent" and ans["seq"], (st, ans)
    print("POST .../signals/send: a frame answered as queued goes out  OK")


def test_secrets(lab: Lab) -> None:
    def stored():
        return lab.state.config.get_can_bus(OFF)

    path, token = f"/buses/{OFF}", "s2n_top-secret"
    old = lab.api("GET", path)[1]["adapter"]
    args = {"url": "http://gw.lab:8080", "token": token, "bitrate": 500000, "password": ""}
    st, ans = lab.api("PATCH", path, {"adapter": {"backend": "pythoncan", "pythoncan": {
        "interface": "ser2netweb", "channel": "lab", "args": args}}}, token=ADMIN_T)
    assert st == 200 and token not in json.dumps(ans), (st, ans["adapter"])
    assert stored().adapter.pythoncan.args == args, stored().adapter.pythoncan.args
    st, _a = lab.api("POST", f"{path}/save-default", token=ADMIN_T)
    assert st == 200, st
    for get in (path, "/buses", f"{path}/default"):
        for st, ans in (lab.api("GET", get, token=VIEW_T), lab.ui("GET", get, user="view")):
            assert st == 200 and token not in json.dumps(ans), f"the token is shown: {get}"
    shown = lab.api("GET", path)[1]
    assert shown["adapter"]["pythoncan"]["args"] == {**args, "token": REDACTED}, shown
    # sent back masked: kept; another one: taken; one without a stored one: left out
    st, ans = lab.api("PUT", path, shown, token=ADMIN_T)
    assert st == 200 and ans["changed"] is False, (st, ans.get("changed"))
    assert stored().adapter.pythoncan.args == args, "the masked token replaced the stored one"
    st, ans = lab.api("PATCH", path, {"adapter": {"pythoncan": {"args": {
        "token": "other", "api_key": REDACTED, "password": None}}}}, token=ADMIN_T)
    assert st == 200 and stored().adapter.pythoncan.args == {
        "url": args["url"], "token": "other", "bitrate": 500000}, (st, ans)
    st, ans = lab.api("PATCH", path, {"adapter": old, "mqtt": {
        "host": "broker", "password": "mqtt-secret"}}, token=ADMIN_T)
    assert st == 200 and ans["mqtt"]["password"] == REDACTED, (st, ans)
    st, ans = lab.api("PATCH", path, {"mqtt": None}, token=ADMIN_T)
    assert st == 200 and ans["mqtt"]["host"] == "", (st, ans)
    assert stored().mqtt.password == "" and not ans["mqtt"]["password"], "the password stayed"
    # the same on PUT; null for the password alone
    for body in ({"mqtt": None}, {"mqtt": {"password": None}}):
        lab.api("PATCH", path, {"mqtt": {"host": "broker", "password": "again"}},
                token=ADMIN_T)
        assert stored().mqtt.password == "again"
        full = {**lab.api("GET", path)[1], **body}
        st, ans = lab.api("PUT", path, full, token=ADMIN_T)
        assert st == 200 and stored().mqtt.password == "", (st, body)
    print("python-can arguments: a token masked and kept; mqtt null removes its password  OK")


def test_lifecycle_answers(lab: Lab) -> None:
    async def fails(bus):
        return "python-can is not installed (pip install python-can)"

    can = lab.state.can
    assert lab.api("POST", f"/buses/{QUIET}/stop")[0] == 200
    st, ans = lab.ui("POST", f"/buses/{QUIET}/restart")
    assert st == 409 and ans["detail"] == "The CAN bus is not running: start it first.", ans
    can._start = fails
    try:
        lab.api("POST", f"/buses/{QUIET}/start")
        assert lab.state.config.get_can_bus(QUIET).enabled and lab.hub(QUIET) is None
        st, ans = lab.ui("POST", f"/buses/{QUIET}/restart")
        assert st == 409 and ans["reason"] == "stopped", (st, ans)
        assert "python-can is not installed" in ans["detail"], ans["detail"]
        lent = can.lend.is_lent
        can.lend.is_lent = lambda bid: bid == QUIET
        try:
            st, ans = lab.ui("POST", f"/buses/{QUIET}/restart")
        finally:
            can.lend.is_lent = lent
        assert st == 409 and "lent out" in ans["detail"], ans["detail"]
        st, ans = lab.ui("POST", f"/buses/{QUIET}/stop")
        assert st == 200 and ans["changed"] is True, ans.get("changed")
        st, ans = lab.ui("POST", f"/buses/{QUIET}/stop")
        assert st == 200 and ans["changed"] is False, "stopped already"
    finally:
        del can._start
    print("restart names why the bus can't run; stop of a bus that is on says changed  OK")


def test_result_text_js() -> None:
    script = r"""
function t(key, text) { return text; }
console.log(JSON.stringify(DATA.map(function (c) { return resultText(c[0], c[1]); })));
"""
    refused = [[code, text] for code, text in can_routes.TX_REFUSALS.items()]
    others = [["failed", "no-ack"], ["failed", "the adapter refused the frame"], ["sent", None],
              ["failed", "session-closed"]]
    got = node_run("can.js", (r"\n  var RESULTS = \{.*?\n  \};\n",
                              r"\n  function resultText\(.*?\n  \}\n"), script, refused + others)
    if got is None:
        print("SKIP: node is not installed: can.js's resultText is not run")
        return
    for (code, text), shown in zip(refused, got, strict=False):
        if code != "bad-frame":    # (the page has no words of its own for it)
            assert text not in shown and shown.startswith("refused: "), f"{code}: {shown}"
    assert got[len(refused):] == [
        "failed: nobody acknowledged it",
        "failed: the adapter is bus-off or gone (the adapter refused the frame)", "sent",
        "no result: the bus stopped or started anew first (it may have gone out all the "
        "same)"], got[len(refused):]
    print("can.js resultText: a refusal's reason once, a failure's error beside it  OK")


def main() -> None:
    tests = (test_bittiming_off_loop, test_pcap_places, test_replay_json_limit,
             test_stream_authorization, test_periodic_limit, test_frames_after_restart,
             test_signal_send_goes_out, test_secrets, test_lifecycle_answers)
    only = os.environ.get("ONLY_TESTS", "").split(",") if os.environ.get("ONLY_TESTS") else None
    with Lab() as lab:
        for test in tests:
            if only is None or test.__name__ in only:
                test(lab)
    test_result_text_js()
    print("\nPASS: CAN routes: limits and refusals")


if __name__ == "__main__":
    main()
