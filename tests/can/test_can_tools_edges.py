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
    a send by signal values and a capture with a signal trigger wait for the databases'
    reading and answer as usual; past signals.LOAD_WAIT_S, with no database, or after a
    reading that failed (the file listed with why): refused as before;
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
    # failed, it is refused as before. The reading is held at a gate that opens once the
    # requests wait for it - or, when they don't wait (the bug), once they have answered.
    from ser2netweb.can import signals as sg
    sig = lab.state.can.extras(LAB).signals
    gate, answered = threading.Event(), threading.Event()
    failing: set[str] = set()
    real_load = sg.DatabaseStore.load

    def held_load(store, name):
        assert gate.wait(30), "the test's gate was never opened"
        if name in failing:
            raise sg.SignalsError("bad-database", f"{name}: unreadable for the test")
        return real_load(store, name)

    def opener(waiting: int) -> threading.Thread:
        gate.clear()
        answered.clear()

        def run() -> None:   # (a condition polled, bounded)
            end = time.monotonic() + 20
            while len(getattr(sig, "_waiters", ())) < waiting and not answered.is_set() \
                    and time.monotonic() < end:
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
        """Requests sent at once (method, path, body, token): [(status, answer)]."""
        async def calls():
            return await asyncio.gather(*(lab.app._call(
                m, "/api/v1/can" + path, None, {"Authorization": f"Bearer {tok}"}, "127.0.0.1",
                "127.0.0.1:8080", body) for m, path, body, tok in reqs))
        return [(st, _answer(text)) for st, _h, text in lab.run(calls())]

    def attach(names: list[str]) -> None:
        st, ans = lab.api("PATCH", f"/buses/{LAB}", {"signals": {"databases": names}},
                          token=ADMIN_T)
        assert st == 200, ans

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
        # attached by a live change, then everything that needs it, at once
        attach([])
        assert sig.wait_loaded(10) and not len(sig.index)
        th = opener(8)
        attach(["wait.dbc"])
        trigger = {"kind": "signal", "signal": {"message": "Fast", "signal": "Speed",
                                                "op": ">", "value": 1}}
        (start, nodes, msgs, decoded, values, dbs, sent, cap) = together(
            ("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]}, OP_T),
            ("GET", f"/buses/{LAB}/restbus", None, VIEW_T),
            ("GET", f"/buses/{LAB}/signals/messages", None, VIEW_T),
            ("GET", f"/buses/{LAB}/signals/decode?id=101&data=3C14000000000000", None, VIEW_T),
            ("GET", f"/buses/{LAB}/signals", None, VIEW_T),
            ("GET", f"/buses/{LAB}/databases", None, VIEW_T),
            ("POST", f"/buses/{LAB}/signals/send", {"message": "Fast"}, OP_T),
            ("POST", f"/buses/{LAB}/captures", {"label": "wait", "start": trigger}, OP_T))
        done(th)
        assert start[0] == 200 and start[1]["running"] is True, start
        assert nodes[0] == 200 and {n["name"]: n["messages"] for n in nodes[1]["available"]} \
            == {"SIM": 5, "DUT": 1, "GW": 0}, nodes
        assert "Fast" in [m["name"] for m in msgs[1]["messages"]], msgs
        assert decoded[0] == 200 and decoded[1]["message"] == "Medium", decoded
        assert [(d["name"], d["loaded"]) for d in values[1]["databases"]] == \
            [("wait.dbc", True)] and values[1]["decoding"] is True, values
        assert [(d["name"], d["loaded"]) for d in dbs[1]["databases"]] == [("wait.dbc", True)], dbs
        assert sent[0] == 200 and sent[1]["result"] in ("sent", "queued"), sent
        assert cap[0] == 201 and cap[1]["result"]["phase"] == "armed", cap
        st, ans = lab.api("POST", f"/buses/{LAB}/captures/{cap[1]['id']}/stop")
        assert st == 200, ans
        assert lab.api("POST", f"/buses/{LAB}/restbus/stop")[0] == 200
        # a reading longer than the wait: answered as before once LOAD_WAIT_S is over
        attach([])
        assert sig.wait_loaded(10)
        gate.clear()
        bound, sg.LOAD_WAIT_S = sg.LOAD_WAIT_S, 0.2
        try:
            attach(["wait.dbc"])
            st, ans = lab.api("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]})
            assert st == 409 and ans["reason"] == "no-database" and sig.reading, ans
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
        start, dbs = together(("POST", f"/buses/{LAB}/restbus/start", {"nodes": ["SIM"]}, OP_T),
                              ("GET", f"/buses/{LAB}/databases", None, VIEW_T))
        done(th)
        assert start[0] == 409 and start[1]["reason"] == "no-database", start
        assert [(d["name"], d["loaded"], d["error"]) for d in dbs[1]["databases"]] == \
            [("wait.dbc", False, "wait.dbc: unreadable for the test")], dbs
    finally:
        sg.DatabaseStore.load = real_load
        gate.set()
    attach([])
    assert lab.api("DELETE", f"/buses/{LAB}/databases/wait.dbc", token=ADMIN_T)[0] == 200
    print("(#276) the signals, the simulation, the database list and a signal trigger wait for "
          "the databases' reading after an upload or an attach, bounded; no database, or a "
          "reading that failed: refused as before  OK")


def main():
    t0 = time.monotonic()
    test_result_csv()
    test_tool_field_kinds()
    test_bittiming_with_the_adapter()
    with Lab() as lab:
        test_jobs_and_logs(lab)
        test_databases_of_a_stopped_bus(lab)
        test_signals_and_restbus(lab)
        test_requests_wait_for_the_reading(lab)
    print(f"ALL OK ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
