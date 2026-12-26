"""CAN recordings in the REST API (/api/v1/can, a bearer token) and their web UI twin
(/api/can, the session cookie and the CSRF header), against a real server with simulated
buses (tests/_can_server.py: "lab" and "peer" take part on one simulated bus, "quiet"
listens on it, "off" is switched off) and a serial mapping on a pseudo-terminal:

  * the flight recorder: GET .../ring downloads what the ring holds (candump, CSV, pcapng,
    gzip; the last seconds, a sequence range, an identifier filter; read back by
    ser2netweb.can.formats; X-Frames says how many), for viewers; a stopped bus 409, a bad
    parameter 400; POST .../recordings keeps it as a file of the bus (operators);
  * captures: armed with an identifier + data trigger, the peer sends the trigger frame,
    the capture has the frames from before it (the ring) and after it, finishes by itself
    and its file is listed; fired by hand (an external trigger) and stopped; only its
    owner or an admin changes it; a viewer can't start one; bad specs 400; the UI twin
    refuses in Turkish on a Turkish page;
  * files: listed with size, time, format and `writing`, downloaded as they are (audited),
    deleted by operators (a viewer: 403), one being written or replayed refused (409) and
    left by "delete all"; only names of the bus's own list are served: another bus's file, a
    planted link, "..", a made-up name are 404;
  * replays: of a recording (JSON) and of an uploaded file (the body, streamed to disk,
    with its settings in the query; .gz too): the peer receives the frames, remapped and
    filtered; pause, step, step mode, resume, stop; a refused one (the quiet bus listens
    only) and a finished one leave no upload behind; a body over the limit is 413; a file
    that is no CAN log 400; viewers 403;
  * timelines (operators only, also for reading): CAN frames of lab, decoded briefly with
    its database, and what the serial device sends, on one time line; a serial text
    ("HardFault") marks the CAN side and starts a capture with its history; export as
    text, CSV and JSON; stop, remove; the owner or an admin only;
  * the continuous trace is an admin's bus setting (PATCH record): on, files written,
    off again, without a restart of the bus;
  * the pages: the Recording tab for everybody, Replay for operators, the timeline's page
    for operators; the polls are not logged.

The serial part needs POSIX pseudo-terminals (skipped on Windows with a SKIP line). It
binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_record_api.py
"""
from __future__ import annotations

import csv
import gzip
import http.client
import io
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC
from tests._can_server import (ADMIN_T, LAB, OFF, OP_T, PEER, PW, QUIET, VIEW_T, Api, config,
                         running, signed_in, until)
from tests._server import Browser, Server, free_port

from ser2netweb.can.formats import read_frames

MID = "ser000000001"
RAW = {"Content-Type": "application/octet-stream"}


def fetch(base: str, path: str, token: str | None = None, browser: Browser | None = None,
          method: str = "GET", data: bytes | None = None, headers: dict | None = None):
    """(status, headers, raw body) of a call (a download)."""
    h = dict(headers or {})
    prefix = "/api/can" if browser is not None else "/api/v1/can"
    url = base + (path if path.startswith("/api") or path.startswith("/can") else prefix + path)
    if token:
        h["Authorization"] = f"Bearer {token}"
    if browser is not None:
        if method not in ("GET", "HEAD"):
            h["X-CSRF-Token"] = browser.csrf()
        return browser._open(urllib.request.Request(url, data=data, headers=h, method=method))
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h,
                                                          method=method), timeout=60)
        return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def frames_of(raw: bytes, name: str) -> list:
    buf = io.BytesIO(gzip.decompress(raw) if name.endswith(".gz") else raw)
    buf.name = name[:-3] if name.endswith(".gz") else name
    return [r.frame for r in read_frames(buf)]


def send(api: Api, bid: str, frames: list) -> dict:
    st, out = api.post(f"/buses/{bid}/send", frames)
    assert st == 200, (st, out)
    return out


def wait_job(api: Api, path: str, timeout: float = 30.0, state: str = "") -> dict:
    out: dict = {}

    def done() -> bool:
        st, j = api.get(path)
        out.clear()
        out.update(j if st == 200 else {})
        if state:
            return st == 200 and ((j.get("result") or {}).get("phase") == state
                                  or j["state"] == state)
        return st == 200 and j["state"] not in ("starting", "running")

    until(done, timeout, f"{path} {state or 'finished'}")
    return out


def files_of(api: Api, bid: str) -> list:
    st, out = api.get(f"/buses/{bid}/recordings")
    assert st == 200, (st, out)
    return out["files"]


class Pty:
    """A pseudo-terminal pair: the mapping opens the tty, the test is the device."""

    def __init__(self) -> None:
        self.master, self.slave = os.openpty()
        self.path = os.ttyname(self.slave)
        self.stop = threading.Event()
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self) -> None:
        while not self.stop.is_set():
            try:
                if not os.read(self.master, 4096):
                    return
            except OSError:
                return

    def write(self, data: bytes) -> None:
        os.write(self.master, data)

    def close(self) -> None:
        self.stop.set()
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


def test_recordings() -> None:
    pty = Pty() if hasattr(os, "openpty") else None
    if pty is None:
        print("SKIP: the serial part of the timeline needs pseudo-terminals (POSIX)")
    mappings = [{"id": MID, "name": "console", "enabled": True,
                 "serial": {"port": pty.path if pty else "/dev/ttyNOPE-rec"},
                 "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                             "port": free_port()}}]
    try:
        with Server(config(mappings=mappings)) as srv:
            try:
                _recordings(srv, pty)
            except BaseException:
                print("--- server log (tail) ---\n" + srv.output()[-5000:])
                raise
    finally:
        if pty is not None:
            pty.close()


def _recordings(srv: Server, pty: Pty | None) -> None:
    base = srv.base
    viewer, operator, admin = Api(base, VIEW_T), Api(base, OP_T), Api(base, ADMIN_T)
    for bid in (LAB, PEER, QUIET):
        running(admin, bid)
    op_b, op2_b, view_b = signed_in(base, "op"), signed_in(base, "op2"), signed_in(base, "view")
    ui_op, ui_op2, ui_view = Api(base, browser=op_b), Api(base, browser=op2_b), \
        Api(base, browser=view_b)
    traces = os.path.join(srv.data, "traces", "can")

    # ---------------------------------------------------------------- flight recorder
    send(operator, PEER, [{"id": "150", "data": f"{i:02x}11"} for i in range(20)]
         + [{"id": "1F0", "data": "aa"}])
    time.sleep(0.3)
    st, h, raw = fetch(base, f"/buses/{LAB}/ring?last_s=60", VIEW_T)
    assert st == 200 and h["Content-Disposition"].startswith('attachment; filename="lab-'), \
        (st, h)
    got = frames_of(raw, "x.log")
    assert int(h["X-Frames"]) == len(got) >= 21, (h["X-Frames"], len(got))
    assert [f.data for f in got if f.can_id == 0x150][:3] == [b"\x00\x11", b"\x01\x11",
                                                               b"\x02\x11"], got[:3]
    first, last = int(h["X-First-Seq"]), int(h["X-Last-Seq"])
    st, h, raw = fetch(base, f"/buses/{LAB}/ring?format=csv&gzip=true&ids=1F0", VIEW_T)
    assert st == 200 and h["Content-Type"] == "application/gzip", (st, h["Content-Type"])
    assert h["Content-Disposition"].endswith('.csv.gz"'), h["Content-Disposition"]
    assert [f.can_id for f in frames_of(raw, "x.csv.gz")] == [0x1F0]
    st, h, raw = fetch(base, f"/buses/{LAB}/ring?format=pcapng&after_seq={first}"
                       f"&until_seq={first + 4}&exclude=true&ids=1F0", VIEW_T)
    seqs = frames_of(raw, "x.pcapng")
    assert st == 200 and len(seqs) == 4, (st, len(seqs))
    st, h, raw = fetch(base, f"/buses/{LAB}/ring", browser=view_b)
    assert st == 200 and int(h["X-Last-Seq"]) >= last, (st, h)
    for bad in ("format=nope", "last_s=abc", "gzip=maybe", "ids=zz", "format=blf&gzip=1"):
        st, _h, raw = fetch(base, f"/buses/{LAB}/ring?{bad}", VIEW_T)
        assert st == 400, (bad, st, raw[:200])
    assert fetch(base, f"/buses/{OFF}/ring", VIEW_T)[0] == 409
    assert fetch(base, "/buses/nosuchbus/ring", VIEW_T)[0] == 404
    st, out = viewer.post(f"/buses/{LAB}/recordings", {"last_s": 30})
    assert st == 403, (st, out)
    st, out = operator.post(f"/buses/{LAB}/recordings", {"last_s": 30, "label": "kept",
                                                          "format": "asc"})
    assert st == 201 and out["state"] == "done" and out["user"] == "api-token:robot", out
    kept = out["result"]["files"][0]
    assert kept.startswith(f"{LAB}-kept-") and kept.endswith(".asc"), kept
    assert out["result"]["frames"] >= 21, out["result"]
    print("flight recorder: the ring as candump, CSV.gz, pcapng (window, seq range, filter) "
          "for viewers, kept as a file by operators; 400 / 404 / 409  OK")

    # ---------------------------------------------------------------- captures
    trig = {"label": "fault", "format": "candump", "pre_s": 30, "post_s": 0.5,
            "start": {"kind": "frame", "can_id": "1A5", "data": "DEAD"}}
    st, out = viewer.post(f"/buses/{LAB}/captures", trig)
    assert st == 403, (st, out)
    for bad, why in (({**trig, "start": {"kind": "frame", "can_id": "zz"}}, "can_id"),
                     ({**trig, "oops": 1}, "unknown"), ({**trig, "format": "nope"}, "format"),
                     ({**trig, "pre_s": -1}, "pre_s")):
        st, out = operator.post(f"/buses/{LAB}/captures", bad)
        assert st == 400 and out["reason"] == "bad-request" and why in out["detail"], out
    assert operator.post(f"/buses/{OFF}/captures", trig)[0] == 409
    st, cap = operator.post(f"/buses/{LAB}/captures", trig)
    assert st == 201 and cap["kind"] == "capture" and cap["result"]["phase"] == "armed", cap
    cid = cap["id"]
    send(operator, PEER, [{"id": "1A5", "data": "BEEF"}, {"id": "1A5", "data": "DEADBEEF"}])
    time.sleep(0.2)
    send(operator, PEER, [{"id": "160", "data": "01"}])
    done = wait_job(operator, f"/buses/{LAB}/captures/{cid}")
    r = done["result"]
    assert done["state"] == "done" and r["end_reason"] == "post-trigger time over", done
    assert r["trigger"]["kind"] == "frame" and "1A5" in r["trigger"]["detail"].upper(), r
    assert r["pre_frames"] >= 22, r          # what the peer sent before, from the ring
    names = {f["name"]: f for f in files_of(viewer, LAB)}
    assert r["files"] and r["files"][0] in names, (r["files"], names)
    f = names[r["files"][0]]
    assert f["format"] == "candump" and not f["writing"] and f["size"] == r["bytes"] > 0, f
    st, h, raw = fetch(base, f"/buses/{LAB}/recordings/{r['files'][0]}", VIEW_T)
    got = frames_of(raw, "c.log")
    assert st == 200 and h["Content-Type"].startswith("text/plain"), (st, h)
    datas = [(x.can_id, x.data) for x in got]
    assert (0x1A5, b"\xde\xad\xbe\xef") in datas and (0x1A5, b"\xbe\xef") in datas, datas
    assert (0x160, b"\x01") in datas and (0x150, b"\x00\x11") in datas, datas
    st, caps = viewer.get(f"/buses/{LAB}/captures")
    assert st == 200 and caps["captures"][0]["id"] == cid, caps
    # by hand: armed for an external trigger, fired, then stopped by its owner
    st, cap = ui_op.post(f"/buses/{LAB}/captures", {"label": "hand", "pre_s": 1,
                                                     "start": {"kind": "external"}})
    assert st == 201 and cap["result"]["phase"] == "armed", cap
    hid = cap["id"]
    st, out = ui_op2.post(f"/buses/{LAB}/captures/{hid}/fire", {})
    assert st == 403 and out["reason"] == "not-allowed", out
    st, out = operator.post(f"/buses/{LAB}/captures/{hid}/stop")
    assert st == 403, "another user's (the token's) capture"
    st, out = ui_op.post(f"/buses/{LAB}/captures/{hid}/fire", {"detail": "bench"})
    assert st == 200, out
    wait_job(ui_op, f"/buses/{LAB}/captures/{hid}", state="recording")
    st, out = ui_op.post(f"/buses/{LAB}/captures/{hid}/stop")
    assert st == 200 and out["state"] == "done" and out["result"]["stopped_by"] == "op", out
    assert "external: bench" in out["result"]["trigger"]["detail"], out["result"]["trigger"]
    # a long one, stopped by an admin; while it writes, its file can't be deleted
    st, cap = operator.post(f"/buses/{LAB}/captures", {"label": "long"})
    lid = cap["id"]
    cap = wait_job(operator, f"/buses/{LAB}/captures/{lid}", state="recording")
    send(operator, PEER, [{"id": "170", "data": "02"}])
    until(lambda: (operator.get(f"/buses/{LAB}/captures/{lid}")[1]["result"] or {})
          .get("files"), 10, "the long capture's file")
    writing = operator.get(f"/buses/{LAB}/captures/{lid}")[1]["result"]["files"][0]
    assert {f["name"]: f for f in files_of(viewer, LAB)}[writing]["writing"] is True
    st, out = operator.delete(f"/buses/{LAB}/recordings/{writing}")
    assert st == 409 and out["failed"][0]["detail"] == "being written", out
    st, out = admin.post(f"/buses/{LAB}/captures/{lid}/stop")
    assert st == 200 and out["state"] == "done", out
    tr_b = Browser(base)
    tr_b.get("/lang/tr")
    tr_b.login("op", PW)
    st, out = Api(base, browser=tr_b).post(f"/buses/{QUIET}/captures",
                                           {"start": {"kind": "state", "states": ["nope"]}})
    assert st == 400 and out["detail"].startswith("Reddedildi: "), out
    assert Api(base, browser=tr_b).get(f"/buses/{LAB}/captures/nosuchjob")[1]["detail"] \
        == "Böyle bir yakalama yok (bitenler bir saat saklanır)."
    print("captures: an ID + data trigger from the peer with the ring's history and the time "
          "after it, its file listed and served; by hand (fire, stop) by its owner only, an "
          "admin may; viewers 403; bad specs 400 (in Turkish on a Turkish page)  OK")

    # ---------------------------------------------------------------- files
    other = os.path.join(traces, f"{PEER}-mine-20260101T000000Z.log")
    with open(other, "w") as fh:
        fh.write("(1.000000) can0 123#01\n")
    if hasattr(os, "symlink"):
        try:
            os.symlink(os.path.join(srv.data, "config.json"),
                       os.path.join(traces, f"{LAB}-link-20260101T000000Z.log"))
        except OSError:
            pass
    listed = {f["name"] for f in files_of(viewer, LAB)}
    assert f"{LAB}-link-20260101T000000Z.log" not in listed, "a link is no file of the bus"
    for name in (os.path.basename(other), f"{LAB}-link-20260101T000000Z.log", "..",
                 "%2E%2E%2Fconfig.json", f"{LAB}-nosuch.log"):
        st, _h, raw = fetch(base, f"/buses/{LAB}/recordings/{name}", VIEW_T)
        assert st == 404, (name, st, raw[:100])
    assert fetch(base, f"/buses/{PEER}/recordings/{os.path.basename(other)}", VIEW_T)[0] == 200
    st, _h, raw = fetch(base, f"/buses/{LAB}/recordings/{kept}", browser=view_b)
    assert st == 200 and raw.startswith(b"date "), raw[:40]
    st, out = viewer.delete(f"/buses/{LAB}/recordings/{kept}")
    assert st == 403, out
    st, out = ui_view.delete(f"/buses/{LAB}/recordings/{kept}")
    assert st == 403, out
    st, out = ui_op.delete(f"/buses/{LAB}/recordings/{kept}")
    assert st == 200 and out["deleted"] == [kept], out
    assert operator.delete(f"/buses/{LAB}/recordings/{kept}")[0] == 404
    with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
        audit = fh.read()
    for action in ("api_can_export", "can_export", "api_can_recording_download",
                   "can_recording_download", "can_recording_delete"):
        assert f"\t{action}\t" in audit, action
    print("files: listed with size/time/format/writing, served only from the bus's own list "
          "(not another bus's, a link, '..'), deleted by operators, audited  OK")

    # ---------------------------------------------------------------- replays
    log = "".join(f"({1000 + i * 0.01:.6f}) can0 {0x120 + (i % 2):03X}#{i:02X}\n"
                  for i in range(10))
    st, out = viewer.call("POST", f"/buses/{LAB}/replays?name=a.log", raw=log.encode(),
                          headers=RAW)
    assert st == 403, (st, out)
    st, out = operator.call("POST", f"/buses/{QUIET}/replays?name=a.log", raw=log.encode(),
                            headers=RAW)
    assert st == 409 and out["reason"] == "listen-only", out
    st, out = operator.call("POST", f"/buses/{LAB}/replays?name=a.log", raw=b"not a log\n",
                            headers=RAW)
    assert st == 400 and out["reason"] == "bad-request", out
    st, out = operator.call("POST", f"/buses/{LAB}/replays?name=a.log&speed=zz",
                            raw=log.encode(), headers=RAW)
    assert st == 400, out
    after = viewer.get(f"/buses/{PEER}/frames?after=0&limit=1")[1]["last_seq"]
    st, rp = operator.call("POST", f"/buses/{LAB}/replays?name=trace.log.gz&speed=2"
                           "&ids=120&remap=120%3D1B0", raw=gzip.compress(log.encode()),
                           headers=RAW)
    assert st == 201 and rp["kind"] == "replay" and rp["result"]["file"] == "trace.log.gz", rp
    done = wait_job(operator, f"/buses/{LAB}/replays/{rp['id']}")
    assert done["state"] == "done" and done["result"]["sent"] == 5, done
    st, fr = viewer.get(f"/buses/{PEER}/frames?after={after}&limit=100")
    seen = [(f["id"], f["data"]) for f in fr["frames"] if not f["tx"]]
    assert seen == [("1B0", f"{i:02x}") for i in range(0, 10, 2)], seen
    uploads = os.path.join(srv.data, "can", LAB, "replay")
    until(lambda: not os.listdir(uploads), 5, "the upload deleted")
    # a recording, in step mode: paused, a step, step mode off, stopped
    rec = {"file": r["files"][0], "loops": 0, "ids": "150", "step": True, "gap_ms": 50}
    st, rp = ui_op.post(f"/buses/{LAB}/replays", rec)
    assert st == 201 and rp["result"]["step_mode"] is True, rp
    path = f"/buses/{LAB}/replays/{rp['id']}"
    played = {f["name"]: f for f in files_of(viewer, LAB)}[rec["file"]]
    assert played["replaying"] is True and played["writing"] is False, played
    st, out = operator.delete(f"/buses/{LAB}/recordings/{rec['file']}")
    assert st == 409 and out["failed"][0]["detail"] == "being replayed", out
    time.sleep(0.5)
    st, out = ui_op.post(path + "/step", {"count": 3})
    until(lambda: ui_op.get(path)[1]["result"]["sent"] >= 3, 10, "three steps")
    st, out = ui_op2.post(path + "/pause")
    assert st == 403, out
    st, out = ui_op.post(path + "/pause")
    assert st == 200 and out["result"]["paused"] is True, out
    assert ui_op.post(path + "/step", {"count": 0})[0] == 400
    assert ui_op.post(path + "/step-mode", {"on": "yes"})[0] == 400
    st, out = ui_op.post(path + "/step-mode", {"on": False})
    assert st == 200 and out["result"]["step_mode"] is False, out
    st, out = ui_op.post(path + "/resume")
    assert st == 200 and out["result"]["paused"] is False, out
    until(lambda: ui_op.get(path)[1]["result"]["sent"] > 3, 10, "replaying again")
    st, out = ui_op.post(path + "/stop")
    assert st == 200 and out["state"] == "cancelled" and out["result"]["stopped_by"] == "op", out
    st, out = ui_op.post(f"/buses/{LAB}/replays", {"file": "nosuch.log"})
    assert st == 404, out
    st, lst = viewer.get(f"/buses/{LAB}/replays")
    assert st == 200 and [j["id"] for j in lst["replays"]][:2] == [rp["id"], done["id"]], lst
    # over the limit: refused before the body is read, nothing kept
    from ser2netweb.web.routes.can_record import REPLAY_UPLOAD_MAX
    host, port = base.split("//")[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.putrequest("POST", f"/api/v1/can/buses/{LAB}/replays?name=big.log")
    conn.putheader("Authorization", f"Bearer {OP_T}")
    conn.putheader("Content-Type", "application/octet-stream")
    conn.putheader("Content-Length", str(REPLAY_UPLOAD_MAX + 1))
    conn.endheaders()
    conn.send(b"(1.0) can0 123#01\n" * 100)
    resp = conn.getresponse()
    assert resp.status == 413, resp.status
    conn.close()
    assert not os.listdir(uploads), os.listdir(uploads)
    print("replays: an uploaded .gz (remapped, filtered, speed 2) and a recording in step "
          "mode (step, pause, resume, stop) by its owner only; refusals 403/400/409/413; "
          "uploads deleted at the end  OK")

    # ---------------------------------------------------------------- timelines
    st, h, _raw = fetch(base, f"/buses/{LAB}/databases/lab.dbc", ADMIN_T, method="PUT",
                        data=DBC.encode(), headers=RAW)
    assert st == 201, st
    st, out = viewer.get("/timelines")
    assert st == 403, (st, out)
    assert ui_view.get("/timelines")[0] == 403
    rules = []
    if pty is not None:
        until(lambda: f"serial open: {pty.path}" in srv.output(), 15, "the mapping's port")
        rules = [{"kind": "serial", "label": "fault", "mapping": MID, "pattern": "HardFault",
                  "capture": {"label": "tl", "pre_s": 5, "post_s": 0.3}, "capture_bus": LAB}]
    spec = {"label": "bench", "buses": [LAB], "mappings": [MID] if pty else [],
            "rules": rules, "hold_ms": 50}
    st, tl = ui_op.post("/timelines", {"buses": ["nosuchbus"]})
    assert st == 404 and tl["reason"] == "not-found", tl
    st, tl = ui_op.post("/timelines", spec)
    assert st == 201 and tl["kind"] == "timeline" and tl["state"] == "running", tl
    assert tl["labels"][f"can:{LAB}"] == "lab", tl["labels"]
    tid = tl["id"]
    time.sleep(0.4)
    send(operator, PEER, [{"id": "100", "data": "00f40100000000ff"}])   # Fast: Speed 50 km/h
    if pty is not None:
        pty.write(b"boot ok\r\n*** HardFault at 0x0800\r\n")

    def items() -> list:
        st, out = ui_op.get(f"/timelines/{tid}/items?after=0&limit=5000")
        assert st == 200, out
        return out["items"]

    until(lambda: any(i.get("decoded", "").startswith("Fast") for i in items()), 10,
          "the decoded frame on the timeline")
    fast = next(i for i in items() if i.get("decoded", "").startswith("Fast"))
    assert "Speed=50 km/h" in fast["decoded"] and fast["source"] == f"can:{LAB}", fast
    if pty is not None:
        until(lambda: any(i["kind"] == "mark" for i in items()), 10, "the serial mark")
        got = items()
        data = "".join(i["text"] for i in got if i["kind"] == "data")
        assert "HardFault" in data and all(i["source"] == f"serial:{MID}" for i in got
                                           if i["kind"] == "data"), got
        mark = next(i for i in got if i["kind"] == "mark")
        assert mark["source"] == f"can:{LAB}" and "HardFault" in mark["text"], mark
        assert [i["seq"] for i in got] == sorted(i["seq"] for i in got)
        tlc = None

        def capture_done() -> bool:
            nonlocal tlc
            st, view = ui_op.get(f"/timelines/{tid}")
            caps = view["params"]["rules"][0]["captures"]
            if caps:
                tlc = operator.get(f"/buses/{LAB}/captures/{caps[0]}")[1]
            return bool(tlc) and tlc["state"] == "done"
        until(capture_done, 15, "the timeline's capture")
        assert tlc["result"]["pre_frames"] >= 1 and tlc["result"]["files"], tlc["result"]
    st, out = ui_op.get(f"/timelines/{tid}/items?after=0&limit=0")
    assert st == 400, out
    st, h, raw = fetch(base, f"/timelines/{tid}/export?format=csv", browser=op_b)
    rows = list(csv.reader(io.StringIO(raw.decode())))
    assert st == 200 and rows[0][:3] == ["seq", "time", "source"] and int(h["X-Items"]) == \
        len(rows) - 1 >= 1, (st, rows[:2])
    st, h, raw = fetch(base, f"/api/v1/can/timelines/{tid}/export?format=json", OP_T)
    assert st == 200 and isinstance(json.loads(raw), list), (st, raw[:80])
    st, h, raw = fetch(base, f"/api/v1/can/timelines/{tid}/export?format=text"
                       f"&sources=can:{LAB}", OP_T)
    assert st == 200 and f"can:{LAB}" in raw.decode() and "serial:" not in raw.decode()
    assert fetch(base, f"/api/v1/can/timelines/{tid}/export?format=xml", OP_T)[0] == 400
    st, out = ui_op2.post(f"/timelines/{tid}/stop")
    assert st == 403, out
    st, lst = operator.get("/timelines")
    assert st == 200 and lst["timelines"][0]["id"] == tid and \
        {b["id"] for b in lst["sources"]["buses"]} >= {LAB, PEER}, lst
    st, out = ui_op.post(f"/timelines/{tid}/stop")
    assert st == 200 and out["state"] == "done", out
    assert ui_op.get(f"/timelines/{tid}/items")[0] == 200, "readable after it ended"
    st, out = admin.delete(f"/timelines/{tid}")
    assert st == 200 and out == {"deleted": tid}, out
    assert ui_op.get(f"/timelines/{tid}")[0] == 404
    print("timelines: lab's frames decoded briefly and the serial console on one line, a "
          "HardFault marks the CAN side and starts a capture with history; export CSV, JSON, "
          "text by source; operators only (viewers 403 for reading too), owner/admin stop "
          f"and remove{'' if pty else ' (serial part skipped)'}  OK")

    # ---------------------------------------------------------------- continuous trace
    st, out = operator.patch(f"/buses/{LAB}", {"record": {"trace": True}})
    assert st == 403, out
    before = viewer.get(f"/buses/{LAB}/status")[1]["since"]
    st, out = admin.patch(f"/buses/{LAB}", {"record": {"trace": True, "format": "trc"}})
    assert st == 200 and out["record"]["trace"] is True, out
    until(lambda: (viewer.get(f"/buses/{LAB}/recordings")[1].get("trace") or {})
          .get("state") == "running", 10, "the continuous trace")
    send(operator, PEER, [{"id": "180", "data": "03"}])
    until(lambda: any(f["name"].startswith(f"{LAB}-trace-") and f["writing"]
                      for f in files_of(viewer, LAB)), 10, "the trace's file")
    st, out = operator.delete(f"/buses/{LAB}/recordings")
    assert st == 200 and any(f["detail"] == "being written" for f in out["failed"]), out
    assert all(f["writing"] for f in files_of(viewer, LAB)), "delete all leaves the open one"
    st, out = admin.patch(f"/buses/{LAB}", {"record": {"trace": False}})
    assert st == 200 and viewer.get(f"/buses/{LAB}/status")[1]["since"] == before, \
        "no restart of the bus"
    until(lambda: not any(f["writing"] for f in files_of(viewer, LAB)), 10, "trace closed")
    print("continuous trace: an admin's setting (operators 403), on and off without a "
          "restart; delete all leaves the file being written  OK")

    # ---------------------------------------------------------------- pages
    st, _h, page = view_b.get(f"/can/{LAB}")
    assert st == 200 and 'data-tab="recording"' in page and 'data-tab="replay"' not in page
    assert "/static/can-record.js?v=" in page and 'id="rec-capture"' not in page
    st, _h, page = op_b.get(f"/can/{LAB}")
    assert 'data-tab="replay"' in page and 'id="rec-capture"' in page and \
        'id="rec-trace"' not in page and f'value="{MID}"' in page
    st, _h, page = signed_in(base, "admin").get(f"/can/{LAB}")
    assert 'id="rec-trace"' in page
    assert view_b.get("/can/timeline")[0] == 403
    st, _h, page = op_b.get("/can/timeline")
    assert st == 200 and "data-tl-form" in page and f'value="{LAB}"' in page
    assert 'id="can-timeline"' in op_b.get("/can")[2]
    assert 'id="can-timeline"' not in view_b.get("/can")[2]
    log = srv.output()
    for quiet in (f"/api/can/buses/{LAB}/recordings ", f"/api/can/buses/{LAB}/captures ",
                  f"/api/can/timelines/{tid}/items"):
        assert f"GET {quiet}" not in log, quiet
    print("pages: Recording for everybody, Replay and captures for operators, the trace "
          "settings for admins, the timeline page for operators; polls not logged  OK")


def main() -> None:
    test_recordings()
    print("\nPASS: CAN recordings via REST and the pages")


if __name__ == "__main__":
    main()
