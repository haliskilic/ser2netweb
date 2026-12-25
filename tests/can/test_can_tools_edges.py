"""The CAN tools' calls at their edges (ser2netweb/web/routes/can_tools.py), in this process
on simulated buses (tests/can/test_can_routes_edges.py's Lab: "lab", "peer" and "quiet"
run, "off" is switched off):

  * a job's result as CSV: its fields, params, result and error, then each table of its
    kind (rows of objects under the union of their keys, plain values under "value"; an
    empty or missing table left out); a value's text from a value table (none for a value
    no integer can hold);
  * the bit-timing calculator with the limits a bus's adapter reports (listed first, and
    used), refused for a bus that is gone (404), stopped (409); a number out of range or
    no number 400;
  * jobs: a body that is no JSON, a job or result that is not there (404), a log file
    that is no body (400); a refusal in the page's language;
  * the databases of a bus that does not run: stored (parsed, attached, the store's
    listing with one that is missing), a 17th refused, an attach or detach that can't be
    kept refused (400) and nothing changed, a file name that is none 404, removed from the
    store, then 404;
  * signals and the rest-bus simulation of a bus that does not run (empty answers, 409
    for what needs it running) and of one that runs: a history time that is no number,
    nodes that are no list, values that are no list or miss a part, a send without its
    message (400 each);
  * (#276) right after an upload, or an attach by a live change, the rest-bus start,
    the simulation's nodes, the messages, a frame decoded, the signals, the database list,
    a send by signal values and a capture with signal triggers (once for both) wait for
    the databases' reading and answer as usual; the simulation's stop and reset and a
    plot's history don't wait; past signals.LOAD_WAIT_S, with no database, or after a
    reading that failed (the file listed with why): refused as before; a call that waited
    takes the bus's extras as they are after the wait;
  * (#281) a database file deleted right after its attach by a PATCH goes once the bus has
    read it, not while it reads it; one held open for a moment (Windows) is tried again;
    one attached again by a PATCH while the DELETE waits stays (`kept`); one held open
    past the retries answers 500 save_failed (REST and the page's text), detached all the
    same, and goes with the next DELETE;
  * a tool form's field type from a job parameter's type hint (can_toolspec.py): an
    optional one (X | None) is an X field; a union of types, a dict or a list of other
    items is a JSON field.

Calls the web app in this process (no socket). Run: python3 tests/can/test_can_tools_edges.py
"""
from __future__ import annotations

import asyncio
import csv
import io
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC
from tests._can_server import ADMIN_T, LAB, OFF, OP_T, VIEW_T
from tests.can.test_can_routes_edges import Lab, LabBackend, Refusing, _answer

from ser2netweb import live
from ser2netweb.can.config import DATABASES_MAX
from ser2netweb.config import ConfigError
from ser2netweb.web.routes import can_tools


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def test_result_csv():
    status = {"id": "j1", "kind": "expect", "bus": "lab", "user": "ann", "state": "done",
              "verdict": "fail", "summary": "2 missing", "created": 1.5, "started": None,
              "params": {"timing": True, "frames": [1, 2]},
              "result": {"counts": {"missing": 2}, "missing": [{"id": "100", "n": 1},
                                                               {"id": "101", "late": True}],
                         "different": [3, {"a": 1}], "extra": [], "timing": "n/a"},
              "error": {"code": "internal", "detail": "x"}}
    rows = _rows(can_tools.result_csv(status))
    fields = {r[0]: r[1] for r in rows if len(r) == 2}
    assert rows[0] == ["field", "value"] and fields["id"] == "j1" and fields["started"] == ""
    assert fields["params.timing"] == "True" and fields["params.frames"] == "[1,2]"
    assert fields["result.counts.missing"] == "2" and fields["error.code"] == "internal"
    at = rows.index(["# missing"])
    assert rows[at + 1:at + 4] == [["id", "n", "late"], ["100", "1", ""], ["101", "", "True"]]
    at = rows.index(["# different"])
    assert rows[at + 1:at + 4] == [["value"], ["3"], ['{"a":1}']]
    assert ["# extra"] not in rows and ["# timing"] not in rows
    # a table under a part that is no object is no table; a kind without tables has none
    rows = _rows(can_tools.result_csv({"kind": "canfdtest", "result": {"problems": [1]}}))
    assert not any(r and r[0].startswith("#") for r in rows), rows
    rows = _rows(can_tools.result_csv({"kind": "generator", "result": {"steps": [{"a": 1}]}}))
    assert not any(r and r[0].startswith("#") for r in rows), rows

    class Sig:
        choices, is_float = {1: "On", 0: "Off"}, False

    assert can_tools._choice(Sig, 1) == "On" and can_tools._choice(Sig, 7) is None
    assert can_tools._choice(Sig, float("inf")) is None
    assert can_tools._choice(Sig, float("nan")) is None
    # a refusal in the page's language: a text of its own, else the hub's
    assert can_tools._refusal_text("busy", "x").startswith("Too many jobs run")
    assert can_tools._refusal_text("locked", "") == \
        "Somebody else holds the lock of this CAN bus (its status says who)."
    assert can_tools._refusal_text("tx-failed", "boom") == "Refused: boom"
    print("a job's result as CSV: fields, params, result, error and the kind's tables; "
          "value names; refusal texts  OK")


def test_tool_field_kinds():
    from typing import Optional, Union

    from ser2netweb.web.routes.can_toolspec import _kind_of
    for hint, kind in ((int, "int"), (Optional[float], "float"), (int | None, "int"),
                       (bool | None, "bool"), (str | None, "text"),
                       (Optional[list[int]], "ints"), (list[float] | None, "floats"),
                       (Union[int, str], "json"), (int | str | None, "json"), (dict, "json"),
                       (list[bytes], "json"), (list, "json")):
        assert _kind_of(hint) == kind, (hint, _kind_of(hint), kind)
    print("tool forms: an optional parameter is a field of its type; a union, a dict or a "
          "list of other items is JSON  OK")


def test_bittiming_with_the_adapter():
    LabBackend.limits = True
    try:
        with Lab(backend=LabBackend) as lab:
            lab.until(lambda: (lab.hub(LAB).link().detail or {}).get("bittiming_const"),
                      what="the adapter's limits")
            st, ans = lab.api("GET", f"/bittiming/controllers?bus={LAB}", token=VIEW_T)
            first = ans["controllers"][0]
            assert st == 200 and first["name"] == "adapter" and first["clock"] == 40_000_000 \
                and first["nominal"]["name"] == "mcp251xfd" and \
                first["title"] == "mcp251xfd (reported by the adapter)", first
            st, ans = lab.api("GET", f"/bittiming?controller=adapter&bus={LAB}&bitrate=500000",
                              token=VIEW_T)
            assert st == 200 and ans["controller"]["name"] == "adapter", ans
            assert ans["can_clock"] == 40_000_000 and ans["best"]["bitrate"] == 500000 and \
                ans["best"]["error_percent"] == 0 and ans["count"] >= 1, ans["best"]
            for query, status in (("controller=adapter&bus=nope00000001&bitrate=500000", 404),
                                  (f"controller=adapter&bus={OFF}&bitrate=500000", 409)):
                st, ans = lab.api("GET", f"/bittiming?{query}", token=VIEW_T)
                assert st == status, (query, st, ans)
            st, ans = lab.api("GET", "/bittiming/registers?controller=adapter&bus=nope00000001"
                                     "&brp=1", token=VIEW_T)
            assert st == 404 and ans["error"] == "not_found", ans
            # (a bus the list is asked about that is gone: the known controllers only)
            st, ans = lab.api("GET", "/bittiming/controllers?bus=nope00000001", token=VIEW_T)
            assert st == 200 and ans["controllers"][0]["name"] != "adapter", ans
            st, ans = lab.api("GET", "/bittiming?controller=mcp2515&bitrate=2000000",
                              token=VIEW_T)
            assert st == 400 and ans["detail"] == "bitrate must be between 1 and 1e+06", ans
            st, ans = lab.ui("GET", "/bittiming?controller=mcp2515&bitrate=fast", user="view")
            assert st == 400 and ans["detail"] == \
                "The calculator can’t take that: bitrate must be a number", ans
    finally:
        LabBackend.limits = False
    print("bit timing: the adapter's reported limits listed first and used; a gone bus 404, "
          "a stopped one 409; numbers out of range or no numbers 400  OK")


def test_jobs_and_logs(lab: Lab):
    st, ans = lab.api("POST", f"/buses/{LAB}/jobs", raw=b"{oops")
    assert st == 400 and ans["error"] == "invalid_json", ans
    for method, path in (("DELETE", "jobs/feedfeedfeedfeed"),
                         ("GET", "jobs/feedfeedfeedfeed/result?format=csv")):
        st, ans = lab.api(method, f"/buses/{LAB}/{path}")
        assert st == 404 and ans["detail"] == "no job of this bus has this id", (path, ans)
    st, ans = lab.ui("DELETE", f"/buses/{LAB}/jobs/feedfeedfeedfeed")
    assert st == 404 and ans["detail"].startswith("No such job"), ans
    st, ans = lab.api("POST", "/frames-from-log?name=x.log", raw=b"",
                      content_type="text/plain")
    assert st == 400 and ans["detail"] == "the log file is the body", ans
    st, ans = lab.ui("POST", "/frames-from-log?name=x.log", raw=b"")
    assert st == 400 and ans["detail"] == "Choose a log file first.", ans
    print("jobs: bad JSON 400, a job or result that is not there 404, a log upload without "
          "its file 400  OK")


def test_databases_of_a_stopped_bus(lab: Lab):
    def put(name: str, q: str = ""):
        return lab.api("PUT", f"/buses/{OFF}/databases/{name}{q}", raw=DBC.encode(),
                       token=ADMIN_T, content_type="application/octet-stream")

    st, ans = put("body.dbc")
    assert st == 201 and ans["database"]["loaded"] and ans["database"]["attached"], ans
    assert ans["database"]["messages"] == 6 and "SIM" in ans["database"]["nodes"], ans
    assert lab.state.config.get_can_bus(OFF).signals.databases == ["body.dbc"]
    st, ans = put("spare.dbc", q="?attach=false")
    assert st == 201 and ans["database"]["attached"] is False, ans
    # one the bus attaches whose file is gone: listed, with why
    lab.state.config.get_can_bus(OFF).signals.databases.append("gone.dbc")
    st, ans = lab.api("GET", f"/buses/{OFF}/databases", token=VIEW_T)
    rows = {d["name"]: d for d in ans["databases"]}
    assert st == 200 and list(rows) == ["body.dbc", "gone.dbc", "spare.dbc"], ans
    assert rows["body.dbc"]["attached"] and rows["body.dbc"]["loaded"] is False and \
        rows["body.dbc"]["size"] == len(DBC.encode()) and rows["body.dbc"]["error"] == ""
    assert rows["gone.dbc"]["error"] == "the file is not there" and \
        rows["gone.dbc"]["size"] is None
    assert rows["spare.dbc"]["attached"] is False
    lab.state.config.get_can_bus(OFF).signals.databases.remove("gone.dbc")
    # an attach that can't be kept: refused, the bus attaches what it did
    with Refusing(lab, ConfigError("refused for the test")):
        st, ans = put("spare.dbc")
        assert st == 400 and ans == {"error": "validation", "detail": "refused for the test"}
        st, ans = lab.api("DELETE", f"/buses/{OFF}/databases/body.dbc", token=ADMIN_T)
        assert st == 400 and ans["detail"] == "refused for the test", ans
    assert lab.state.config.get_can_bus(OFF).signals.databases == ["body.dbc"]
    # the 17th attached database
    stored = lab.state.config.get_can_bus(OFF)
    stored.signals.databases = [f"d{i}.dbc" for i in range(DATABASES_MAX)]
    st, ans = put("spare.dbc")
    assert st == 400 and f"At most {DATABASES_MAX} databases" in ans["detail"], ans
    stored.signals.databases = ["body.dbc"]
    # removing: a name that is none 404; one not attached goes from the store, then 404
    st, ans = lab.api("DELETE", f"/buses/{OFF}/databases/..%2Fx.dbc", token=ADMIN_T)
    assert st == 404 and ans["detail"] == "no such database file", ans
    st, ans = lab.ui("DELETE", f"/buses/{OFF}/databases/con.dbc", user="admin")
    assert st == 404 and ans["detail"] == "No such database file.", ans
    st, ans = lab.api("DELETE", f"/buses/{OFF}/databases/spare.dbc", token=ADMIN_T)
    assert st == 200 and ans["deleted"] == "spare.dbc" and \
        [d["name"] for d in ans["databases"]] == ["body.dbc"], ans
    st, ans = lab.api("DELETE", f"/buses/{OFF}/databases/spare.dbc", token=ADMIN_T)
    assert st == 404, ans
    print("databases of a stopped bus: stored and parsed, listed from the store (a missing "
          "file says so), the 17th and edits that can't be kept refused, bad names 404, "
          "removed from the store  OK")


def test_signals_and_restbus(lab: Lab):
    # a bus that does not run: what it has is empty, what needs it running is refused
    st, ans = lab.api("GET", f"/buses/{OFF}/signals", token=VIEW_T)
    assert st == 200 and ans["running"] is False and ans["messages"] == [] and \
        ans["decoding"] is False and [d["name"] for d in ans["databases"]] == ["body.dbc"], ans
    st, ans = lab.api("GET", f"/buses/{OFF}/signals/messages", token=VIEW_T)
    assert st == 200 and ans == {"id": OFF, "messages": [], "nodes": [], "running": False}
    st, ans = lab.api("GET", f"/buses/{OFF}/signals/history?message=Fast&signal=Speed",
                      token=VIEW_T)
    assert st == 409 and ans["reason"] == "stopped", ans
    st, ans = lab.api("POST", f"/buses/{OFF}/signals/send", {"message": "Fast"})
    assert st == 409 and ans["reason"] == "stopped", ans
    st, ans = lab.api("POST", f"/buses/{LAB}/signals/send", raw=b"[1,")
    assert st == 400 and ans["error"] == "invalid_json", ans
    st, ans = lab.api("GET", f"/buses/{OFF}/restbus", token=VIEW_T)
    assert st == 200 and ans["running"] is False and ans["bus_running"] is False and \
        ans["autostart"] is False, ans
    st, ans = lab.api("POST", f"/buses/{OFF}/restbus/stop")
    assert st == 409 and ans["reason"] == "stopped", ans
    st, ans = lab.api("POST", f"/buses/{LAB}/restbus/start", raw=b"nodes")
    assert st == 400 and ans["error"] == "invalid_json", ans
    # a running bus: requests out of shape
    st, ans = lab.api("GET", f"/buses/{LAB}/signals/history?message=Fast&signal=Speed"
                             "&since=yesterday", token=VIEW_T)
    assert st == 400 and ans["detail"] == "since: ns since the epoch", ans
    st, ans = lab.ui("GET", f"/buses/{LAB}/signals/history?since=x", user="view")
    assert st == 400 and ans["detail"] == "since must be a time in ns.", ans
    for path, body, detail in (
            ("start", {"nodes": "SIM"}, "nodes: a list of node names"),
            ("start", {"nodes": ["SIM", 1]}, "nodes: a list of node names"),
            ("values", {"values": []}, "{message, signal, value} or {values: [...]}"),
            ("values", {"values": "x"}, "{message, signal, value} or {values: [...]}"),
            ("values", {"message": "Fast", "signal": "Speed"},
             "a value is {message, signal, value}"),
            ("values", {"values": [{"message": "Fast", "signal": 1, "value": 2}]},
             "a value is {message, signal, value}"),
            ("send", {"message": 256}, "name the message to send")):
        method = "PUT" if path == "values" else "POST"
        st, ans = lab.api(method, f"/buses/{LAB}/restbus/{path}", body)
        assert st == 400 and ans["reason"] == "bad-request" and ans["detail"] == detail, \
            (path, body, st, ans)
    st, ans = lab.ui("POST", f"/buses/{LAB}/restbus/send", {})
    assert st == 400 and ans["detail"] == "Refused: name the message to send", ans
    print("signals and the rest-bus simulation: a stopped bus's empty answers and 409s; a "
          "running one's requests out of shape 400  OK")


def test_requests_wait_for_the_reading(lab: Lab):
    # (#276) a bus's databases are read after the request that asked for it was answered
    # (an upload, an attach): what needs them next waits for that reading (at most
    # signals.LOAD_WAIT_S), then answers as usual; with no database, or a reading that
    # failed, it is refused as before; what doesn't need them (the simulation's stop and
    # reset, a plot's history) answers at once. The reading is held at a gate that opens
    # once every request either waits for it or has answered: one that answered without
    # waiting fails at its own check, which names it.
    from ser2netweb.can import signals as sg
    sig = lab.state.can.extras(LAB).signals
    gate, answered = threading.Event(), threading.Event()
    finished, failing = [0], set()
    real_load = sg.DatabaseStore.load

    def held_load(store, name):
        assert gate.wait(30), "the test's gate was never opened"
        if name in failing:
            raise sg.SignalsError("bad-database", f"{name}: unreadable for the test")
        return real_load(store, name)

    def opener(requests: int) -> threading.Thread:
        gate.clear()
        answered.clear()
        finished[0] = 0

        def run() -> None:   # (a condition polled, bounded)
            end = time.monotonic() + 20
            while len(getattr(sig, "_waiters", ())) + finished[0] < requests \
                    and not answered.is_set() and time.monotonic() < end:
                time.sleep(0.005)
            gate.set()
        th = threading.Thread(target=run, daemon=True)
        th.start()
        return th

    def done(th: threading.Thread) -> None:
        answered.set()
        th.join(30)
        assert sig.wait_loaded(10) and getattr(sig, "_waiters", []) == [], "still reading"

    def together(*reqs):
        """Requests sent at once (name, method, path, body, token): {name: (status, answer)}."""
        async def one(m, path, body, tok):
            out = await lab.app._call(m, "/api/v1/can" + path, None,
                                      {"Authorization": f"Bearer {tok}"}, "127.0.0.1",
                                      "127.0.0.1:8080", body)
            finished[0] += 1
            return out

        async def calls():
            return await asyncio.gather(*(one(*r[1:]) for r in reqs))
        return {r[0]: (st, _answer(text)) for r, (st, _h, text) in zip(reqs, lab.run(calls()))}

    def attach(names: list[str]) -> None:
        st, ans = lab.api("PATCH", f"/buses/{LAB}", {"signals": {"databases": names}},
                          token=ADMIN_T)
        assert st == 200, ans

    def counted(name: str) -> list:
        """Calls of the signals' `name` (wait_loaded, loaded) from now on (an instance spy)."""
        calls, real = [], getattr(sig, name)

        def spy(*a, **k):
            calls.append(a)
            return real(*a, **k)
        setattr(sig, name, spy)
        return calls

    # no database at all: refused at once, as before
    st, ans = lab.api("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]})
    assert st == 409 and ans["reason"] == "no-database", ans
    st, ans = lab.ui("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]})
    assert st == 409 and ans["detail"] == "This CAN bus has no database attached.", ans
    sg.DatabaseStore.load = held_load
    try:
        # the upload, then the rest-bus simulation started at once
        th = opener(1)
        st, ans = lab.api("PUT", f"/buses/{LAB}/databases/wait.dbc", raw=DBC.encode(),
                          token=ADMIN_T, content_type="application/octet-stream")
        start = lab.api("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]})
        done(th)
        assert start[0] == 200 and start[1]["running"] is True, start
        assert st == 201 and [(d["name"], d["loaded"]) for d in ans["databases"]] == \
            [("wait.dbc", True)], ans
        assert lab.api("POST", f"/buses/{LAB}/restbus/stop")[0] == 200
        # attached by a live change, then everything that needs it, at once (a capture
        # with a signal start and stop trigger waits once)
        attach([])
        assert sig.wait_loaded(10) and not len(sig.index)
        trigger = {"kind": "signal", "signal": {"message": "Fast", "signal": "Speed",
                                                "op": ">", "value": 1}}
        th = opener(8)
        attach(["wait.dbc"])
        got = together(
            ("restbus start", "POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]}, OP_T),
            ("restbus nodes", "GET", f"/buses/{LAB}/restbus", None, VIEW_T),
            ("messages", "GET", f"/buses/{LAB}/signals/messages", None, VIEW_T),
            ("decode", "GET", f"/buses/{LAB}/signals/decode?id=101&data=3C14000000000000",
             None, VIEW_T),
            ("signals", "GET", f"/buses/{LAB}/signals", None, VIEW_T),
            ("databases", "GET", f"/buses/{LAB}/databases", None, VIEW_T),
            ("send", "POST", f"/buses/{LAB}/signals/send", {"message": "Fast"}, OP_T),
            ("capture", "POST", f"/buses/{LAB}/captures",
             {"label": "wait", "start": trigger, "stop": trigger}, OP_T))
        done(th)

        def ok(name, test):
            st, ans = got[name]
            assert test(st, ans), (name, st, ans)
        ok("restbus start", lambda st, a: st == 200 and a["running"] is True)
        ok("restbus nodes", lambda st, a: st == 200 and {n["name"]: n["messages"] for n in
                                                         a["available"]} == {"SIM": 5, "DUT": 1,
                                                                             "GW": 0})
        ok("messages", lambda st, a: "Fast" in [m["name"] for m in a["messages"]])
        ok("decode", lambda st, a: st == 200 and a["message"] == "Medium")
        ok("signals", lambda st, a: [(d["name"], d["loaded"]) for d in a["databases"]] ==
           [("wait.dbc", True)] and a["decoding"] is True)
        ok("databases", lambda st, a: [(d["name"], d["loaded"]) for d in a["databases"]] ==
           [("wait.dbc", True)])
        ok("send", lambda st, a: st == 200 and a["result"] in ("sent", "queued"))
        # (armed, or recording already: the simulation started with it sends Fast)
        ok("capture", lambda st, a: st == 201 and a["result"]["phase"] in ("armed", "recording"))
        st, ans = lab.api("POST", f"/buses/{LAB}/captures/{got['capture'][1]['id']}/stop")
        assert st == 200, ans
        # what needs no database answers at once while one is read: the simulation that
        # sends is stopped, its values reset, a plot's history read (another file attached;
        # the one before is decoded meanwhile)
        st, ans = lab.api("PUT", f"/buses/{LAB}/databases/more.dbc?attach=false",
                          raw=DBC.encode(), token=ADMIN_T,
                          content_type="application/octet-stream")
        assert st == 201, ans
        gate.clear()
        attach(["wait.dbc", "more.dbc"])
        waited = counted("loaded")
        try:
            for name, method, path in (("reset", "POST", "restbus/reset"),
                                       ("stop", "POST", "restbus/stop"),
                                       ("history", "GET",
                                        "signals/history?message=Fast&signal=Speed")):
                st, ans = lab.api(method, f"/buses/{LAB}/{path}", token=OP_T)
                assert not waited and st in (200, 400) and sig.reading, \
                    (f"{name} waited for the reading" if waited else name, st, str(ans)[:200])
                if name == "stop":
                    assert ans["stopped"] is True and ans["running"] is False, (name, ans)
        finally:
            del sig.loaded
        # a capture with a signal start and stop trigger waits once (at most LOAD_WAIT_S in
        # all), then takes the index it finds (the one before: Fast is there)
        bound, sg.LOAD_WAIT_S = sg.LOAD_WAIT_S, 0.2
        waits = counted("wait_loaded")
        try:
            st, ans = lab.api("POST", f"/buses/{LAB}/captures",
                              {"label": "late", "start": trigger, "stop": trigger})
            assert st == 201 and len(waits) == 1 and sig.reading, \
                (f"the capture waited {len(waits)} times", st, str(ans)[:200])
            assert lab.api("POST", f"/buses/{LAB}/captures/{ans['id']}/stop")[0] == 200
        finally:
            del sig.wait_loaded
            sg.LOAD_WAIT_S = bound
            gate.set()
        assert sig.wait_loaded(10)
        attach(["wait.dbc"])
        assert sig.wait_loaded(10)
        assert lab.api("DELETE", f"/buses/{LAB}/databases/more.dbc", token=ADMIN_T)[0] == 200
        # a reading longer than the wait: answered as before once LOAD_WAIT_S is over
        attach([])
        assert sig.wait_loaded(10)
        gate.clear()
        bound, sg.LOAD_WAIT_S = sg.LOAD_WAIT_S, 0.2
        try:
            attach(["wait.dbc"])
            st, ans = lab.api("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]})
            assert st == 409 and ans["reason"] == "no-database" and sig.reading, ans
            st, ans = lab.api("POST", f"/buses/{LAB}/captures", {"label": "late",
                                                                 "start": trigger})
            assert st == 400 and "no CAN database" in ans["detail"], ans
        finally:
            sg.LOAD_WAIT_S = bound
            gate.set()
        assert sig.wait_loaded(10) and sig._waiters == [], sig._waiters
        # a reading that fails: refused as before, the file listed with why
        attach([])
        assert sig.wait_loaded(10)
        failing.add("wait.dbc")
        th = opener(2)
        attach(["wait.dbc"])
        got = together(
            ("restbus start", "POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]}, OP_T),
            ("databases", "GET", f"/buses/{LAB}/databases", None, VIEW_T))
        done(th)
        ok("restbus start", lambda st, a: st == 409 and a["reason"] == "no-database")
        ok("databases", lambda st, a: [(d["name"], d["loaded"], d["error"]) for d in
                                       a["databases"]] ==
           [("wait.dbc", False, "wait.dbc: unreadable for the test")])
    finally:
        sg.DatabaseStore.load = real_load
        gate.set()
    attach([])
    assert lab.api("DELETE", f"/buses/{LAB}/databases/wait.dbc", token=ADMIN_T)[0] == 200
    print("(#276) the signals, the simulation, the database list and signal triggers wait for "
          "the databases' reading after an upload or an attach, bounded (a capture once); "
          "stop, reset and a plot's history don't; no database, or a reading that failed: "
          "refused as before  OK")


def test_delete_waits_for_the_reading(lab: Lab):
    # (#281) a database file deleted right after its attach by a PATCH, while the bus
    # reads it: the DELETE waits for that reading before the file goes (Windows can't
    # remove a file another handle has open, or the reading fails), and a file still held
    # open for a moment is tried again. The reading is held at a gate that opens once the
    # DELETE waits for it - or, when it doesn't (the bug), once its answer waits for the
    # database list.
    from ser2netweb.can import signals as sg
    sig = lab.state.can.extras(LAB).signals
    path = os.path.join(lab.state.can.db_folder(LAB), "del.dbc")
    gate, events, refused = threading.Event(), [], []
    real_load, real_remove = sg.DatabaseStore.load, sg.DatabaseStore.remove

    def held_load(store, name):
        assert gate.wait(30), "the test's gate was never opened"
        events.append(f"read {name}" + ("" if os.path.exists(store.path(name)) else ": gone"))
        return real_load(store, name)

    def removed(store, name):
        events.append(f"removed {name}")
        return real_remove(store, name)

    def held_open(store, name):
        if len(refused) < 2:   # (held: a sharing violation, as Windows answers)
            refused.append(name)
            raise PermissionError(13, "The process cannot access the file because it is "
                                      "being used by another process", name)
        return real_remove(store, name)

    def opens(what: str) -> None:
        """The gate opens at the first call of the signals' `what` (an instance spy)."""
        real = getattr(sig, what)

        def spy(*a, **k):
            gate.set()
            return real(*a, **k)
        setattr(sig, what, spy)

    def put() -> None:
        st, ans = lab.api("PUT", f"/buses/{LAB}/databases/del.dbc?attach=false",
                          raw=DBC.encode(), token=ADMIN_T,
                          content_type="application/octet-stream")
        assert st == 201 and os.path.isfile(path), ans

    put()
    sg.DatabaseStore.load, sg.DatabaseStore.remove = held_load, removed
    try:
        st, ans = lab.api("PATCH", f"/buses/{LAB}", {"signals": {"databases": ["del.dbc"]}},
                          token=ADMIN_T)
        assert st == 200 and sig.reading, ans
        opens("wait_loaded")
        opens("loaded")
        st, ans = lab.api("DELETE", f"/buses/{LAB}/databases/del.dbc", token=ADMIN_T)
    finally:
        sg.DatabaseStore.load, sg.DatabaseStore.remove = real_load, real_remove
        for what in ("wait_loaded", "loaded"):
            sig.__dict__.pop(what, None)
        gate.set()
    assert sig.wait_loaded(10)
    assert st == 200 and ans["deleted"] == "del.dbc", (st, ans)
    assert events == ["read del.dbc", "removed del.dbc"], events
    assert not os.path.exists(path) and "del.dbc" not in [
        d["name"] for d in sig.databases()], sig.databases()
    # a file still held open for a moment (by another reader): tried again, then deleted
    put()
    sg.DatabaseStore.remove = held_open
    try:
        st, ans = lab.api("DELETE", f"/buses/{LAB}/databases/del.dbc", token=ADMIN_T)
    finally:
        sg.DatabaseStore.remove = real_remove
    assert st == 200 and refused == ["del.dbc"] * 2, (st, str(ans)[:200], refused)
    assert not os.path.exists(path), "held for a moment: deleted all the same"

    # attached again by a PATCH while the DELETE waits for the reading: the file stays
    async def call(method, path, body=None):
        st, _h, text = await lab.app._call(
            method, f"/api/v1/can{path}", None, {"Authorization": f"Bearer {ADMIN_T}"},
            "127.0.0.1", "127.0.0.1:8080", body)
        return st, _answer(text)

    async def attached_meanwhile():
        delete = asyncio.ensure_future(call("DELETE", f"/buses/{LAB}/databases/del.dbc"))
        while not waiting.is_set():
            assert not delete.done(), ("the DELETE did not wait", delete.result())
            await asyncio.sleep(0.01)
        patched = await call("PATCH", f"/buses/{LAB}", {"signals": {"databases": ["del.dbc"]}})
        gate.set()
        return await delete, patched

    put()
    events.clear()
    gate.clear()
    waiting, real_wait = threading.Event(), sig.wait_loaded

    def wait_spy(*a, **k):
        waiting.set()
        return real_wait(*a, **k)
    sg.DatabaseStore.load, sg.DatabaseStore.remove = held_load, removed
    try:
        st, ans = lab.api("PATCH", f"/buses/{LAB}", {"signals": {"databases": ["del.dbc"]}},
                          token=ADMIN_T)
        assert st == 200 and sig.reading, ans
        sig.wait_loaded = wait_spy
        (st, ans), (pst, pans) = lab.run(attached_meanwhile())
    finally:
        sg.DatabaseStore.load, sg.DatabaseStore.remove = real_load, real_remove
        sig.__dict__.pop("wait_loaded", None)
        gate.set()
    assert sig.wait_loaded(10)
    assert pst == 200, (pst, pans)
    assert st == 200 and ans.get("kept") is True, ("attached again: not kept", st, ans)
    assert os.path.exists(path) and "removed del.dbc" not in events, events
    assert "del.dbc" in lab.state.config.get_can_bus(LAB).signals.databases
    # held open past the retries: 500 save_failed (REST, the page's text), detached all the
    # same; the next DELETE, once the file is free, deletes it
    busy = live.DB_BUSY_RETRY_S

    def always_held(store, name):
        raise PermissionError(13, "The process cannot access the file because it is being "
                                  "used by another process", name)
    sg.DatabaseStore.remove, live.DB_BUSY_RETRY_S = always_held, 0.2
    try:
        st, ans = lab.api("DELETE", f"/buses/{LAB}/databases/del.dbc", token=ADMIN_T)
        ust, uans = lab.ui("DELETE", f"/buses/{LAB}/databases/del.dbc", user="admin")
    finally:
        sg.DatabaseStore.remove, live.DB_BUSY_RETRY_S = real_remove, busy
    assert st == 500 and ans["error"] == "save_failed", (st, str(ans)[:200])
    assert "could not be deleted" in ans["detail"] and "DELETE it again" in ans["detail"], ans
    assert ust == 500 and uans["error"] == "save_failed" and uans["detail"].startswith(
        "The database file del.dbc is detached but could not be deleted"), (ust, uans)
    assert os.path.exists(path), "not deleted"
    assert "del.dbc" not in lab.state.config.get_can_bus(LAB).signals.databases, "attached"
    st, ans = lab.api("DELETE", f"/buses/{LAB}/databases/del.dbc", token=ADMIN_T)
    assert st == 200 and ans["deleted"] == "del.dbc" and not os.path.exists(path), (st, ans)
    print("(#281) a database file deleted right after its attach by PATCH: the reading of it "
          "ends first; one held open for a moment is tried again; one attached again "
          "meanwhile stays (kept); one held open past the retries: 500 save_failed  OK")


async def _settled_again():
    # (#276) a bus started afresh while a call waited for its databases: the call goes on
    # with the extras it has now, not the stopped ones it looked up first
    from types import SimpleNamespace

    from ser2netweb.can.config import CanBusConfig
    old, new = SimpleNamespace(signals=None, restbus="old"), SimpleNamespace(restbus="new")
    now = [old]

    async def loaded():
        now[0] = new    # (restarted meanwhile)
        return True
    old.signals = SimpleNamespace(loaded=loaded)
    calls = can_tools.CanToolCalls(SimpleNamespace(can=SimpleNamespace(
        extras=lambda bid: now[0])))
    bus = CanBusConfig.from_dict({"id": LAB, "name": "lab"})
    assert await calls._restbus(bus) == "new", "the extras looked up before the wait"
    now[0] = old
    assert await calls._restbus(bus, wait=False) == "old", "no wait: as it was"


def test_settled_again():
    asyncio.run(_settled_again())
    print("(#276) a call that waited for the databases takes the bus's extras as they are "
          "after the wait (a bus started afresh meanwhile)  OK")


def main():
    t0 = time.monotonic()
    test_result_csv()
    test_tool_field_kinds()
    test_settled_again()
    test_bittiming_with_the_adapter()
    with Lab() as lab:
        test_jobs_and_logs(lab)
        test_databases_of_a_stopped_bus(lab)
        test_signals_and_restbus(lab)
        test_requests_wait_for_the_reading(lab)
        test_delete_waits_for_the_reading(lab)
    print(f"\nPASS: the CAN tools' calls at their edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
