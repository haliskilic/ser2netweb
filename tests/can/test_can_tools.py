"""The CAN buses' tools in the REST API (/api/v1/can, a bearer token) and their web UI twin
(/api/can, the session cookie and the CSRF header), against a real server with simulated
buses (tests/_can_server.py: "lab" and "peer" take part on one simulated bus, "quiet"
listens on it, "off" is switched off):

  * the diagnosis of a running and of a stopped bus (findings worst first, each with its
    title, explanation, evidence and suggestions), the health report (also logged at
    start-up), in Turkish on a Turkish page;
  * the bit-timing calculator without a bus (MCP2515 125 kbit/s at 8 MHz: CNF 01/B5/01;
    bxCAN BTR 0x001E0003 -> 500 kbit/s; a bad controller or bit rate 400), for viewers;
  * jobs: a responder on "lab" plays the canfdtest device for an echo test from "peer"
    (pass, 50 of 50), started as the person (the hub's audit records name them), listed,
    its result as JSON and CSV; a viewer can't start one (403), a refused one says why
    (peer may not send 77: id-not-allowed, 409), only its owner or an admin cancels it,
    a bus that stops cancels its jobs; the bit-rate scan finds the peer's bit rate;
  * the header names the diagnosis's worst finding and the jobs that run;
  * frames from a log file: the first 10000 (the rest of the file not read), a TRC error
    row without direction skipped, a BLF decompression bomb refused (400) with the reason;
  * every new route is classified by test_route_access and described in openapi.json
    (test_rest_patch).

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_tools.py
"""
from __future__ import annotations

import csv
import io
import struct
import sys
import zlib

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_server import (ADMIN_T, LAB, OFF, OP_T, PEER, QUIET, VIEW_T, Api, bus, config,
                         running, signed_in, until)
from tests._server import Browser, Server

ECHO_RULE = {"id": "100", "reply_id": "101", "reply_mode": "increment"}


def wait_job(api: Api, bid: str, job: str, timeout: float = 60.0) -> dict:
    out: dict = {}

    def done() -> bool:
        st, j = api.get(f"/buses/{bid}/jobs/{job}")
        out.update(j if st == 200 else {})
        return st == 200 and j["state"] not in ("starting", "running")

    until(done, timeout, f"job {job} done")
    return out


def test_tools() -> None:
    with Server(config()) as srv:
        try:
            _tools(srv)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def _tools(srv: Server) -> None:
    base = srv.base
    viewer, operator, admin = Api(base, VIEW_T), Api(base, OP_T), Api(base, ADMIN_T)
    for bid in (LAB, PEER, QUIET):
        running(admin, bid)

    # ---------------------------------------------------------------- diagnosis, health
    st, out = viewer.get(f"/buses/{LAB}/diagnosis")
    assert st == 200 and out["state"] == "running" and isinstance(out["findings"], list), out
    for f in out["findings"]:
        assert {"code", "severity", "title", "explanation", "evidence", "suggestions"} <= set(f)
    ranks = [{"error": 0, "warning": 1, "info": 2}[f["severity"]] for f in out["findings"]]
    assert ranks == sorted(ranks), "worst first"
    st, rep = viewer.get("/health")
    assert st == 200 and {"platform", "python", "findings"} <= set(rep), rep
    # a stopped bus: its own finding, and the computer's (the health report's: python-can
    # missing on a Windows computer without it is an error, so it comes first)
    health = {f["code"] for f in rep["findings"]}
    st, out = viewer.get(f"/buses/{OFF}/diagnosis")
    codes = [f["code"] for f in out["findings"]]
    assert st == 200 and "not-running" in codes and set(codes) - {"not-running"} <= health, out
    assert viewer.get("/buses/nosuchbus/diagnosis")[0] == 404
    st, rep2 = viewer.get("/health?refresh=1")
    assert st == 200 and rep2["time"] >= rep["time"], rep2
    log = srv.output()
    head = "CAN: Linux " if sys.platform.startswith("linux") else f"CAN: {sys.platform}, "
    assert head in log, "health lines logged"
    tr = Browser(base)
    tr.get("/lang/tr")
    tr.login("view", "can-e2e-pass-1")
    st, out = Api(base, browser=tr).get(f"/buses/{OFF}/diagnosis")
    assert st == 200 and [f["title"] for f in out["findings"] if f["code"] == "not-running"
                          ] == ["Hat çalışmıyor"], out
    print("diagnosis: findings worst first (a stopped bus: not-running), the health report, "
          "in the page's language  OK")

    # ---------------------------------------------------------------- bit timing
    st, out = viewer.get("/bittiming?controller=mcp2515&clock=8000000&bitrate=125000")
    assert st == 200 and out["best"]["registers"] == {"CNF1": "0x01", "CNF2": "0xB5",
                                                       "CNF3": "0x01"}, out["best"]
    assert out["count"] >= 1 and out["timings"][0]["bitrate"] == 125000, out
    st, out = viewer.get("/bittiming?controller=fdcan&clock=80000000&bitrate=500000"
                         "&data_bitrate=2000000&sample_point=0.8")
    assert st == 200 and out["data"]["best"]["bitrate"] == 2000000, out.get("data")
    assert abs(out["best"]["sample_point"] - 0.8) < 0.02, out["best"]
    st, out = viewer.get("/bittiming/registers?controller=bxcan&clock=36000000&BTR=0x001E0003")
    assert st == 200 and out["bitrate"] == 500000 and out["brp"] == 4, out
    for bad in ("/bittiming?controller=nosuch&bitrate=500000",
                "/bittiming?controller=bxcan&bitrate=abc", "/bittiming?controller=bxcan",
                "/bittiming/registers?controller=bxcan&BTR=zz",
                "/bittiming/registers?controller=bxcan"):
        st, out = viewer.get(bad)
        assert st == 400 and out["error"] == "invalid_parameter", (bad, st, out)
    st, out = viewer.get(f"/bittiming/controllers?bus={LAB}")
    names = [c["name"] for c in out["controllers"]]
    assert st == 200 and {"kvaser-kcan", "kvaser-rt", "bxcan", "mcp2515", "twai"} <= set(names)
    assert names[0] != "adapter", "the simulated bus reports no limits"
    st, out = viewer.get(f"/bittiming?controller=adapter&bus={LAB}&bitrate=500000")
    assert st == 409 and out["reason"] == "not-supported", out
    view_b = signed_in(base, "view")
    st, out = Api(base, browser=view_b).get("/bittiming?controller=sja1000&clock=16000000"
                                            "&bitrate=500000")
    assert st == 200 and out["best"]["registers"]["BTR0"] == "0x00", out["best"]
    st, _h, page = view_b.get("/can/bittiming")
    assert st == 200 and "data-bt-form" in page and "Kvaser hydra, KCAN core" in page
    assert "/static/can-tools.js?v=" in page and "bt-apply" not in page
    print("bit timing: the calculator for viewers, registers both ways, bad input 400, the "
          "adapter's own limits when it reports them, the page without a bus  OK")

    # ---------------------------------------------------------------- jobs
    st, out = viewer.post(f"/buses/{LAB}/jobs", {"kind": "responder"})
    assert st == 403, (st, out)
    st, out = operator.post(f"/buses/{LAB}/jobs", {"kind": "nosuch"})
    assert st == 400 and out["reason"] == "bad-request", out
    st, out = operator.post(f"/buses/{LAB}/jobs", {"kind": "canfdtest", "params": {"x": 1}})
    assert st == 400 and "Unknown parameters" in out["detail"], out
    st, out = operator.post(f"/buses/{LAB}/jobs", {"kind": "canfdtest", "oops": 1})
    assert st == 400, out
    st, out = operator.post(f"/buses/{PEER}/jobs", {"kind": "canfdtest", "params": {}})
    assert st == 409 and out["reason"] == "id-not-allowed", out   # (peer: 100-1FF only)
    st, out = operator.post(f"/buses/{QUIET}/jobs", {"kind": "canfdtest"})
    assert st == 409 and out["reason"] == "listen-only", out
    st, out = operator.post(f"/buses/{OFF}/jobs", {"kind": "canfdtest"})
    assert st == 409 and out["reason"] == "stopped", out
    # a responder on lab plays the device; the echo test runs from peer
    op_b = signed_in(base, "op")
    ui_op = Api(base, browser=op_b)
    st, resp = ui_op.post(f"/buses/{LAB}/jobs", {"kind": "responder",
                                                  "params": {"rules": [ECHO_RULE]}})
    assert st == 201 and resp["state"] == "running" and resp["user"] == "op", resp
    st, job = operator.post(f"/buses/{PEER}/jobs", {"kind": "canfdtest", "params": {
        "ping_id": "100", "count": 50, "in_flight": 4}})
    assert st == 201 and job["kind"] == "canfdtest" and job["user"] == "api-token:robot", job
    done = wait_job(viewer, PEER, job["id"])
    assert done["state"] == "done" and done["verdict"] == "pass", done
    assert done["result"]["ok"] == 50 and "50 good" in done["summary"], done["summary"]
    st, lst = viewer.get(f"/buses/{PEER}/jobs")
    assert st == 200 and [j["id"] for j in lst["jobs"]] == [job["id"]], lst["jobs"]
    kinds = {k["kind"]: k for k in lst["kinds"]}
    assert {"canfdtest", "sequence", "id-sweep", "generator", "timing-matrix", "latency",
            "expect", "responder", "bitrate-scan"} == set(kinds), kinds
    assert kinds["canfdtest"]["params"]["ping_id"] == "77" and kinds["sequence"][
        "transmits"] is False, kinds["canfdtest"]
    st, raw = viewer.get(f"/buses/{PEER}/jobs/{job['id']}/result?format=json")
    assert st == 200 and raw["id"] == job["id"] and raw["result"]["ok"] == 50, raw
    st, text = viewer.get(f"/buses/{PEER}/jobs/{job['id']}/result?format=csv")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["field", "value"] and ["verdict", "pass"] in rows, rows[:12]
    assert ["result.ok", "50"] in rows, [r for r in rows if r and r[0].startswith("result.")]
    assert viewer.get(f"/buses/{PEER}/jobs/{job['id']}/result?format=xml")[0] == 400
    assert viewer.get(f"/buses/{LAB}/jobs/{job['id']}")[0] == 404, "another bus's job"
    assert viewer.get(f"/buses/{PEER}/jobs/t999999")[0] == 404
    # the header names what runs; only its owner or an admin cancels it
    st, _h, head = view_b.get(f"/api/can/buses/{LAB}/header")
    assert "job runs on this bus" in head and "responder" in head, head
    op2 = Api(base, browser=signed_in(base, "op2"))
    st, out = op2.delete(f"/buses/{LAB}/jobs/{resp['id']}")
    assert st == 403 and out["detail"] == ("That job belongs to somebody else: only an admin "
                                           "may cancel it."), out
    st, out = ui_op.delete(f"/buses/{LAB}/jobs/{resp['id']}")
    assert st == 200 and out["state"] == "cancelled" and out["result"]["replies"] >= 50, out
    st, out = Api(base, browser=view_b).post(f"/buses/{LAB}/jobs", {"kind": "sequence"})
    assert st == 403 and out == "Forbidden: requires the operator role.", out
    st, out = ui_op.post(f"/buses/{LAB}/jobs", {"kind": "sequence"}, csrf=False)
    assert st == 403 and "CSRF" in out, out
    audit = srv.output()
    assert "can_job_start lab: responder" in audit and "by op" in audit, "the person"
    print("jobs: a responder plays the device of an echo test (50/50 pass), started as the "
          "person, listed, JSON and CSV; refusals with their reason; owner or admin cancels  OK")

    # ---------------------------------------------------------------- a bus that stops
    st, resp = operator.post(f"/buses/{LAB}/jobs", {"kind": "responder",
                                                    "params": {"rules": [ECHO_RULE]}})
    assert st == 201, resp
    st, out = operator.post(f"/buses/{LAB}/restart")
    assert st == 200, out
    gone = wait_job(viewer, LAB, resp["id"], 15)
    assert gone["state"] in ("cancelled", "error"), gone
    running(admin, LAB)
    print("a bus that starts afresh cancels its jobs  OK")

    # ---------------------------------------------------------------- the bit-rate scan
    # (a third node takes part: while lab listens, somebody must acknowledge peer's frames)
    ack = bus("", "ack", tx=False)
    ack.pop("id")
    st, acker = admin.post("/buses", ack)
    assert st == 201, acker
    running(admin, acker["id"])
    st, per = operator.post(f"/buses/{PEER}/periodic", {"can_id": "123", "data": "01",
                                                        "period_ms": 20})
    assert st == 201, per
    st, out = viewer.post(f"/buses/{LAB}/jobs", {"kind": "bitrate-scan"})
    assert st == 403
    st, scan = ui_op.post(f"/buses/{LAB}/jobs", {"kind": "bitrate-scan", "params": {
        "bitrates": [500000, 125000], "dwell_ms": 800}})
    assert st == 201, scan
    done = wait_job(viewer, LAB, scan["id"], 60)
    assert done["state"] == "done", done
    found = [f["bitrate"] for f in done["result"]["found"]]
    assert found == [125000], done["result"]
    st, snap = viewer.get(f"/buses/{LAB}/status")
    assert snap["settings"]["wanted"]["bitrate"] == 125000, "the settings were put back"
    assert operator.delete(f"/buses/{PEER}/periodic/{per['job']['id']}")[0] == 200
    assert admin.delete(f"/buses/{acker['id']}")[0] == 200
    print("bit-rate scan: listen-only steps find 125 kbit/s among 500k/125k, settings put "
          "back  OK")

    # ---------------------------------------------------------------- frames from a log file
    log = b"".join(b"(1700000000.%06d) can0 123#%02X\n" % (i, i % 256) for i in range(12_000))
    st, out = operator.call("POST", "/frames-from-log?name=long.log", raw=log)
    assert st == 200 and out["count"] == 10_000 and out["truncated"] is True, (st, out)
    assert out["frames"][1] == {"id": "123", "rtr": False, "fd": False, "brs": False, "len": 1,
                                "data": "01", "t_ms": 0.001}, out["frames"][1]
    st, out = operator.call("POST", "/frames-from-log?name=short.log", raw=log[:200])
    assert st == 200 and out["truncated"] is False and 0 < out["count"] < 10, out
    # a TRC error row without its direction: skipped, not an internal error
    trc = (b";$FILEVERSION=2.1\r\n;$STARTTIME=46355.5\r\n1 0.000 ER 1 x\r\n"
           b"2 1.500 DT 1 0123 Rx - 1 05\r\n")
    st, out = operator.call("POST", "/frames-from-log?name=x.trc", raw=trc)
    assert st == 200 and out["count"] == 1 and out["frames"][0]["data"] == "05", (st, out)
    # a BLF decompression bomb (64 MiB of zeros in 64 KB) is refused, with the reason
    head = struct.pack("<4sLBBBBBBBBQQLL8H8H", b"LOGG", 144, 5, 0, 0, 0, 2, 6, 8, 1, 0, 0, 0,
                       0, *([0] * 16)).ljust(144, b"\0")
    body = struct.pack("<H6xL4x", 2, 128 << 10) + zlib.compress(bytes(64 << 20), 9)
    size = 16 + len(body)
    blf = head + struct.pack("<4sHHLL", b"LOBJ", 16, 1, size, 10) + body + bytes(size % 4)
    st, out = operator.call("POST", "/frames-from-log?name=x.blf", raw=blf)
    assert st == 400 and "holds more than 4 MiB" in out["detail"], (st, out)
    st, out = ui_op.call("POST", "/frames-from-log?name=x.blf", raw=blf)
    assert st == 400 and out["detail"].startswith("That file can’t be read as a CAN log:"), out
    print("frames from a log file: the first 10000 (no more of the file read), a TRC error "
          "row without direction skipped, a BLF decompression bomb refused with the reason  OK")

    # ---------------------------------------------------------------- the pages
    st, _h, page = op_b.get(f"/can/{LAB}")
    for tab in ("signals", "simulation", "tools", "diagnosis", "bittiming"):
        assert f'data-tab="{tab}"' in page, tab
    assert 'data-tool-form="canfdtest"' in page and 'data-tool-form="bitrate-scan"' in page
    assert "/static/can-tools.js?v=" in page and "/static/can-signals.js?v=" in page
    st, _h, page = view_b.get(f"/can/{LAB}")
    assert 'data-tab="tools"' not in page and 'data-tab="diagnosis"' in page
    assert "data-tool-form" not in page, "a viewer gets no tools"
    print("pages: the tools, diagnosis and bit-timing tabs by role  OK")

    # ---------------------------------------------------------------- the request log
    for path in (f"/buses/{LAB}/diagnosis", f"/buses/{LAB}/jobs", f"/buses/{LAB}/signals",
                 f"/buses/{LAB}/restbus"):
        assert Api(base, browser=view_b).get(path)[0] == 200, path
    log = srv.output()
    for path in ("diagnosis", "jobs", "signals", "restbus"):
        assert f"GET /api/can/buses/{LAB}/{path} " not in log, f"{path} is polled: not logged"
    print("the tabs' polls stay out of the request log  OK")


def main() -> None:
    test_tools()
    print("\nPASS: the CAN tools in the REST API and the pages")


if __name__ == "__main__":
    main()
