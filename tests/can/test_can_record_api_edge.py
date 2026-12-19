"""The edges of the CAN recordings' calls (ser2netweb/web/routes/can_record.py), REST
(/api/v1/can, a bearer token, English) and the web UI's twin (/api/can, the session and
the CSRF header), against the app in this process (tests/_asgi.py) with simulated buses
(tests/_can_server.py's: "lab" and "peer" on one simulated bus, "off" switched off):

  * the query and name helpers: true/false words, remap pairs (separators, refusals),
    the names uploads are kept under;
  * files: a .gz recording downloads as gzip; formats a broken python-can can't write are
    offered as not writable; a file that can't be opened is 404 (POSIX); the UI says why a
    file being written or replayed is not deleted;
  * the flight recorder: false flags, two exports at once already running (409 busy,
    REST and UI), python-can installed but broken (409 unavailable), BLF without python-can
    refused in the UI's words, an export failing (500) gives its place back;
  * captures, replays, history replays and timelines: bodies that are no JSON object,
    unknown jobs, a fire with a bad detail, a finished capture fired, a replay without a
    file or with bad settings, a stopped bus (409), an upload that can't be kept (500), a
    full disk (409 low-space, the UI's words), an empty upload (400), a client that goes
    away mid-upload, a large upload looked at for free space as it grows (and refused as
    no CAN log, its folder gone); a timeline of a bus with a database and one without:
    only known messages decoded; bad items / export parameters (400), exports busy (409),
    a timeline removed by someone else (403);
  every upload that is not replayed leaves nothing in the bus's replay folder.

No sockets, no subprocess but the CAN database parser. Run:
python3 tests/can/test_can_record_api_edge.py
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import gzip
import importlib.abc
import importlib.util
import json
import os
import sys
import time
import types
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._asgi import App, cookies, header
from tests._can_db import DBC
from tests._can_server import ADMIN_T, LAB, OFF, OP_T, PEER, PW, VIEW_T, config

from ser2netweb import storage
from ser2netweb.can import record
from ser2netweb.can.formats import read_frames
from ser2netweb.web.routes import can_record
from ser2netweb.web.routes.can_record import (CanRecordCalls, remap_pairs, replay_query,
                                              upload_name)

CSRF = "can-record-edge-csrf"


# ---------------------------------------------------------------------------- helpers
class Client:
    """REST calls with a token, or the web UI's with a signed-in session."""

    def __init__(self, a: App, token: str = "", user: str = "") -> None:
        self.a = a
        self.rest = bool(token)
        self.prefix = "/api/v1/can" if token else "/api/can"
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                      f"{cookies(h)['ser2net_session'][0]}",
                            "X-CSRF-Token": CSRF, "Accept-Language": "en"}

    def call(self, method, path, body=None, raw=None, headers=None):
        """(status, JSON or text, response headers)."""
        h = {**self.headers, **(headers or {})}
        if raw is not None:
            h.setdefault("Content-Type", "application/octet-stream")
        st, rh, text = self.a.call(method, self.prefix + path, json_body=body, raw_body=raw,
                                   headers=h)
        try:
            return st, json.loads(text), rh
        except ValueError:
            return st, text, rh

    def get(self, path, **kw):
        return self.call("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.call("POST", path, body, **kw)

    def delete(self, path, **kw):
        return self.call("DELETE", path, **kw)


def _until(predicate, timeout=15.0, what=""):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or predicate}")
        time.sleep(0.02)


def _run(a: App, coro):
    return a.loop.run_until_complete(coro)


def _send(api: Client, bid: str, frames: list) -> None:
    st, out, _h = api.post(f"/buses/{bid}/send", frames)
    assert st == 200, (st, out)


def _replay_root(a: App, bid: str) -> str:
    return os.path.join(a.state.can.data_path(bid), "replay")


def _uploads(a: App, bid: str) -> list:
    root = _replay_root(a, bid)
    return sorted(os.listdir(root)) if os.path.isdir(root) else []


@contextlib.contextmanager
def patched(obj, name, value):
    real = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, real)


@contextlib.contextmanager
def python_can(state: str):
    """python-can "missing" (import fails, no spec), "spec-less" (a module without a spec)
    or "broken" (found, but its import fails: a dependency missing)."""
    saved = {k: v for k, v in sys.modules.items() if k == "can" or k.startswith("can.")}
    for k in saved:
        del sys.modules[k]

    class Loader(importlib.abc.Loader):
        def create_module(self, spec):
            return None

        def exec_module(self, module):
            raise ImportError("No module named 'msgpack' (a dependency of python-can)")

    class Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            return importlib.util.spec_from_loader("can", Loader()) if name == "can" else None

    finder = Finder()
    if state == "missing":
        sys.modules["can"] = None
    elif state == "spec-less":
        mod = types.ModuleType("can")
        mod.__spec__ = None
        sys.modules["can"] = mod
    else:
        sys.meta_path.insert(0, finder)
    try:
        yield
    finally:
        if finder in sys.meta_path:
            sys.meta_path.remove(finder)
        sys.modules.pop("can", None)
        sys.modules.update(saved)


class Space:
    def __init__(self, full=False):
        self.full = full
        self.paths: list[str] = []

    def __call__(self, path, resuming=False):
        self.paths.append(path)
        if self.full:
            raise storage.LowSpace(errno.ENOSPC, "the disk is almost full (test)")


def _streamed(a: App, path: str, headers: dict, chunks: list, gone: bool = False):
    """POSTs a body in `chunks` (as a client streams it, without a Content-Length); with
    `gone` the client goes away after them. (status (0: none), the answer as JSON)."""
    async def call():
        hdrs = [(b"host", b"127.0.0.1:8080"), (b"content-type", b"application/octet-stream")]
        hdrs += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        p, _, q = path.partition("?")
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                 "http_version": "1.1", "method": "POST", "scheme": "http", "path": p,
                 "raw_path": p.encode(), "query_string": q.encode(), "root_path": "",
                 "headers": hdrs, "client": ("127.0.0.1", 50000),
                 "server": ("127.0.0.1", 8080)}
        steps = [{"type": "http.request", "body": c, "more_body": True} for c in chunks]
        steps.append({"type": "http.disconnect"} if gone else
                     {"type": "http.request", "body": b"", "more_body": False})
        out = {"status": 0, "body": b""}

        async def receive():
            if steps:
                return steps.pop(0)
            await asyncio.sleep(3600)

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
            elif msg["type"] == "http.response.body":
                out["body"] += msg.get("body", b"")

        with contextlib.suppress(Exception):
            await asyncio.wait_for(a.app(scope, receive, send), 30)
        try:
            return out["status"], json.loads(out["body"] or b"null")
        except ValueError:
            return out["status"], out["body"]
    return _run(a, call())


# ---------------------------------------------------------------------------- pure helpers
def test_query_helpers():
    q = {"gzip": "off", "notes": "0", "python_can": "No", "speed": "2.5", "loops": "3",
         "remap": ",123=456;7E0->7E8  18DAF110x:7DF,", "step": "yes"}
    spec = replay_query(q)
    assert spec == {"speed": 2.5, "loops": 3, "step": True,
                    "remap": {"123": "456", "7E0": "7E8", "18DAF110x": "7DF"}}, spec
    assert remap_pairs("") == {} and remap_pairs(" , ; ") == {}
    for bad in ("123", "123=xyz", "123=456=789", "123456789=1"):
        try:
            remap_pairs(bad)
            raise AssertionError(bad)
        except ValueError as e:
            assert "is not ID=ID" in str(e), e
    for bad in ({"step": "maybe"}, {"speed": "fast"}, {"loops": "2.5"}):
        try:
            replay_query(bad)
            raise AssertionError(bad)
        except ValueError as e:
            assert str(e).startswith(next(iter(bad))), e
    names = {"C:\\logs\\run 1.exe": "run_1.exe", "../../etc/passwd": "passwd",
             "trace.ASC.gz": "trace.asc.gz", "": "upload", "...": "upload",
             "a b.log": "a_b.log", "x" * 100 + ".trc": "x" * 64 + ".trc",
             "dump.pcap": "dump.pcap", "noext.gz": "noext.gz"}
    for raw, want in names.items():
        assert upload_name(raw) == want, (raw, upload_name(raw), want)
    print("helpers: true/false words, remap pairs with every separator and their refusals, "
          "the names uploads are kept under  OK")


# ---------------------------------------------------------------------------- the server
def _start(a: App) -> None:
    _run(a, a.state.write_config())
    _run(a, a.state.can.start_all())
    for bid in (LAB, PEER):
        _until(lambda b=bid: getattr(a.state.can.hub(b), "state", "") == "running", 15,
               f"bus {bid} running")


def test_recording_calls():
    with App(config()) as a:
        _start(a)
        try:
            _calls(a)
        finally:
            _run(a, asyncio.to_thread(a.state.can.records.stop_all, 2.0))


def _calls(a: App) -> None:
    view, op, admin = Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T)
    ui_op = Client(a, user="op")      # (one session: a sign-in costs a password hash)
    traces = a.state.can.traces_dir
    _send(op, PEER, [{"id": "150", "data": f"{i:02x}"} for i in range(5)])
    _until(lambda: len(a.state.can.hub(LAB).recent(0, 10)) >= 5, 10, "lab's ring")

    # ------------------------------------------------------------ the flight recorder
    st, raw, h = view.get(f"/buses/{LAB}/ring?gzip=false&notes=0&python_can=off")
    assert st == 200 and header(h, "content-type").startswith("text/plain"), (st, h)
    assert int(header(h, "x-frames")) >= 5 and not raw.startswith("#"), raw[:200]
    with patched(CanRecordCalls, "_exports", can_record.EXPORTS_MAX):
        st, out, _h = view.get(f"/buses/{LAB}/ring")
        assert st == 409 and out["reason"] == "busy" and \
            out["detail"] == "other exports run now: try again in a moment", out
        st, out, _h = ui_op.get(f"/buses/{LAB}/ring")
        assert st == 409 and out["detail"] == "Other exports run now: try again in a moment."
    assert CanRecordCalls._exports == 0
    with python_can("broken"):
        st, out, _h = view.get(f"/buses/{LAB}/ring?format=blf")
        assert st == 409 and out["reason"] == "unavailable" and "python-can" in out["detail"] \
            and "msgpack" in out["detail"], out
        st, files, _h = view.get(f"/buses/{LAB}/recordings")
        assert st == 200 and files["formats"]["blf"] is True, "found: offered (python-can's)"
    with python_can("spec-less"):
        st, files, _h = view.get(f"/buses/{LAB}/recordings")
        assert st == 200 and files["formats"]["blf"] is False and \
            files["formats"]["candump"] is True, files["formats"]
    with python_can("missing"):
        st, out, _h = ui_op.post(f"/buses/{LAB}/captures", {"format": "blf"})
        assert st == 409 and out["reason"] == "unavailable" and out["detail"].startswith(
            "Not possible on this server: Vector BLF files need python-can"), out
    # an export that fails (the temporary file's disk full): 500 with the reason, and its
    # place among the exports running is given back
    def full(*_a, **_kw):
        raise OSError(errno.ENOSPC, "No space left on device")
    with patched(record, "export_ring", full):
        st, out, _h = view.get(f"/buses/{LAB}/ring")
        assert st == 500 and out["error"] == "internal" and out["detail"].startswith(
            "the export failed: ") and "No space left on device" in out["detail"], out
        st, out, _h = ui_op.get(f"/buses/{LAB}/ring?format=csv")
        assert st == 500 and out["detail"].startswith("The export failed: "), out
    assert CanRecordCalls._exports == 0
    print("ring: false flags, exports busy (REST, UI), python-can broken: BLF unavailable "
          "(REST), its formats as python-can tells (no spec: not writable), BLF refused in "
          "the UI's words, a failed export 500 (its place given back)  OK")

    # ------------------------------------------------------------ saved exports, files
    st, out, _h = op.post(f"/buses/{LAB}/recordings", raw=b"{not json",
                          headers={"Content-Type": "application/json"})
    assert st == 400 and out["error"] == "invalid_json", out
    st, out, _h = op.post(f"/buses/{OFF}/recordings", {})
    assert st == 409 and out["reason"] == "stopped", out
    st, job, _h = op.post(f"/buses/{LAB}/recordings", {"gzip": True, "label": "zipped"})
    assert st == 201 and job["state"] == "done", job
    name = job["result"]["files"][0]
    assert name.endswith(".log.gz"), name
    st, body, h = view.call("GET", f"/buses/{LAB}/recordings/{urllib.parse.quote(name)}")
    assert st == 200 and header(h, "content-type") == "application/gzip", (st, h)
    path = os.path.join(traces, name)
    with open(path, "rb") as f:
        frames = read_frames(_named(gzip.decompress(f.read()), name[:-3]))
    assert len(frames) >= 5, frames
    if os.name != "nt" and os.geteuid() != 0:
        os.chmod(path, 0)
        try:
            st, out, _h = view.get(f"/buses/{LAB}/recordings/{urllib.parse.quote(name)}")
            assert st == 404 and out["detail"] == "the bus has no file of this name", out
        finally:
            os.chmod(path, 0o600)
    else:
        print("SKIP: a trace file that can't be opened (POSIX permissions, not root)")
    print("saved export: bad JSON 400, a stopped bus 409, gzip kept as .log.gz and "
          "downloaded as application/gzip; a file that can't be opened 404  OK")

    # ------------------------------------------------------------ captures
    st, out, _h = op.post(f"/buses/{LAB}/captures", raw=b"[1, 2]",
                          headers={"Content-Type": "application/json"})
    assert st == 400 and out == {"error": "invalid_json", "detail": "object expected"}, out
    for call in ("", "/stop", "/fire"):
        method = "GET" if not call else "POST"
        st, out, _h = op.call(method, f"/buses/{LAB}/captures/t999999{call}")
        assert st == 404 and out["detail"] == "no capture of this bus has this id", (call, out)
    st, out, _h = ui_op.get(f"/buses/{LAB}/captures/t999999")
    assert st == 404 and out["detail"].startswith("No such capture"), out
    st, cap, _h = ui_op.post(f"/buses/{LAB}/captures", {"label": "busy", "stop": {
        "kind": "frame", "can_id": "7FF"}})
    assert st == 201, cap
    cid = cap["id"]
    for bad in ({"detail": 5}, {"detail": "x" * 201}, {"detail": "ok", "more": 1}):
        st, out, _h = admin.post(f"/buses/{LAB}/captures/{cid}/fire", bad)
        assert st == 400 and out["detail"] == "{\"detail\": a text}", (bad, out)
    st, out, _h = ui_op.post(f"/buses/{LAB}/captures/{cid}/fire", {"detail": 5})
    assert st == 400 and out["detail"] == "A trigger takes a short text at most.", out
    st, out, _h = ui_op.post(f"/buses/{LAB}/captures/{cid}/fire", raw=b"{oops",
                             headers={"Content-Type": "application/json"})
    assert st == 400 and out["error"] == "invalid_json", out
    _send(op, PEER, [{"id": "151", "data": "01"}])
    _until(lambda: op.get(f"/buses/{LAB}/captures/{cid}")[1]["result"]["file"], 10,
           "the capture's file")
    written = op.get(f"/buses/{LAB}/captures/{cid}")[1]["result"]["file"]
    st, out, _h = ui_op.delete(f"/buses/{LAB}/recordings/{urllib.parse.quote(written)}")
    assert st == 409 and out["failed"] == [{"name": written, "detail":
                                            "being written: stop its recording first"}], out
    st, out, _h = ui_op.post(f"/buses/{LAB}/captures/{cid}/stop")
    assert st == 200 and out["state"] == "done", out
    st, out, _h = ui_op.post(f"/buses/{LAB}/captures/{cid}/fire", {"detail": "late"})
    assert st == 200 and out["state"] == "done" and out["result"]["stop_trigger"] is None, \
        "a finished capture is not fired, its status is the answer"
    print("captures: no object 400, unknown ids 404 (REST, UI), bad fire details 400, a "
          "file being written not deleted (the UI's words), a finished capture's fire  OK")

    # ------------------------------------------------------------ replays
    for body in (b"[]", b"{bad"):
        st, out, _h = op.post(f"/buses/{LAB}/replays", raw=body,
                              headers={"Content-Type": "application/json"})
        assert st == 400 and out["error"] == "invalid_json", (body, out)
    st, out, _h = op.post(f"/buses/{LAB}/replays", {"speed": 2})
    assert st == 400 and out["detail"].startswith("file: the name of one of the bus's"), out
    st, out, _h = ui_op.post(f"/buses/{LAB}/replays", {"file": ""})
    assert st == 400 and out["detail"] == "Pick a recording of this bus, or a file of yours."
    st, out, _h = op.post(f"/buses/{LAB}/replays", {"file": written, "speed": -1})
    assert st == 400 and out["reason"] == "bad-request", out
    off_file = "off000000001-old-20250101T000000Z.log"
    with open(os.path.join(traces, off_file), "w", encoding="utf-8") as f:
        f.write("(1735689600.000000) can0 123#01\n")
    st, out, _h = op.post(f"/buses/{OFF}/replays", {"file": off_file})
    assert st == 409 and out["reason"] == "stopped", out
    st, out, _h = op.post(f"/buses/{LAB}/replays?remap=zz&name=x.log", raw=b"x")
    assert st == 400 and out["error"] == "invalid_parameter" and "is not ID=ID" in \
        out["detail"], out
    st, out, _h = ui_op.post(f"/buses/{LAB}/replays?loops=x", raw=b"x")
    assert st == 400 and out["detail"].startswith("Refused: loops must be"), out
    for call in ("", "/pause", "/step"):
        st, out, _h = op.call("GET" if not call else "POST", f"/buses/{LAB}/replays/t999999"
                              f"{call}")
        assert st == 404 and out["detail"] == "no replay of this bus has this id", out
    # a replay running (forever) keeps its file from being deleted
    st, rep, _h = ui_op.post(f"/buses/{LAB}/replays", {"file": written, "loops": 0,
                                                       "gap_ms": 50})
    assert st == 201, rep
    st, out, _h = admin.post(f"/buses/{LAB}/replays/{rep['id']}/step", raw=b"{x",
                             headers={"Content-Type": "application/json"})
    assert st == 400 and out["error"] == "invalid_json", out
    st, out, _h = ui_op.delete(f"/buses/{LAB}/recordings/{urllib.parse.quote(written)}")
    assert st == 409 and out["failed"][0]["detail"] == "being replayed: stop the replay first"
    st, out, _h = ui_op.post(f"/buses/{LAB}/replays/{rep['id']}/stop")
    assert st == 200 and out["state"] in ("done", "cancelled"), out
    print("replays: bodies that are no object 400, no file 400 (REST, UI), bad settings "
          "400, a stopped bus 409, bad query 400, unknown ids 404, a file being replayed "
          "not deleted (the UI's words)  OK")

    # ------------------------------------------------------------ uploads
    log = b"".join(b"(1735689600.%06d) can0 1%02X#%02X\n" % (i, i, i) for i in range(20))
    root = _replay_root(a, LAB)
    st, out, _h = op.post(f"/buses/{LAB}/replays?name=empty.log", raw=b"")
    assert st == 400 and out["detail"].startswith("the log file is the body"), out
    assert _uploads(a, LAB) == [], "an empty upload leaves nothing"
    # a format no reader has, a .gz whose compressed data is broken, a CSV whose rows are
    # cut short: 400 with the reason (not 500), the upload deleted
    packed = gzip.compress(b"".join(b"(%d.000000) can0 123#00\n" % i for i in range(5000)))
    broken = packed[:200] + bytes(x ^ 0xFF for x in packed[200:400]) + packed[400:]
    for query, body, why in (
            ("name=a.log&format=xyz", log, "replay.format must be one of candump, asc"),
            ("name=b.log.gz", broken, "b.log.gz: Error -3 while decompressing data"),
            ("name=c.csv", b"time,id,data\n1.5\n", "c.csv: no CAN frame in it (line 2: no "
                                                     "id cell)")):
        st, out, _h = op.post(f"/buses/{LAB}/replays?{query}", raw=body)
        assert st == 400 and out["reason"] == "bad-request" and why in out["detail"], \
            (query, st, out)
        st, out, _h = ui_op.post(f"/buses/{LAB}/replays?{query}", raw=body)
        assert st == 400 and why in out["detail"], (query, st, out)
    assert _uploads(a, LAB) == [], "a refused upload leaves nothing"
    full = Space(full=True)
    with patched(storage, "check_space", full):
        st, out, _h = op.post(f"/buses/{LAB}/replays?name=a.log", raw=log)
        assert st == 409 and out["reason"] == "low-space" and "almost full" in out["detail"]
        st, out, _h = ui_op.post(f"/buses/{LAB}/replays?name=a.log", raw=log)
        assert st == 409 and out["detail"].startswith("The disk is almost full: "), out
    assert _uploads(a, LAB) == [], "a refused upload leaves nothing"
    # the client goes away in the middle of an upload: nothing is kept
    st, _out = _streamed(a, f"/api/v1/can/buses/{LAB}/replays?name=gone.log",
                         {"Authorization": f"Bearer {OP_T}"}, [log[:100]], gone=True)
    assert _uploads(a, LAB) == [], ("an upload cut short is deleted", st, _uploads(a, LAB))
    # a large upload: the free space looked at as it grows; no CAN log: refused, deleted
    space = Space()
    junk = [bytes(range(256)) * 2048] * 5 + [b"tail"]     # 2.5 MiB in 512 KiB parts
    with patched(storage, "check_space", space), patched(can_record, "_SPACE_EVERY", 1 << 20):
        st, out = _streamed(a, f"/api/v1/can/buses/{LAB}/replays?name=junk.bin",
                            {"Authorization": f"Bearer {OP_T}"}, junk)
    assert st == 400 and out["reason"] == "bad-request" and "junk.bin" in out["detail"], out
    looked = [p for p in space.paths if p.startswith(root)]
    assert len(looked) == 3, ("the free space at the start and after each MiB written",
                              space.paths)
    assert _uploads(a, LAB) == [], "a refused upload leaves nothing"
    # the uploads' folder can't be made: 500, said
    if os.path.isdir(root):
        os.rmdir(root)                                    # (empty: see above)
    os.makedirs(os.path.dirname(root), exist_ok=True)
    with open(root, "wb"):
        pass
    try:
        st, out, _h = op.post(f"/buses/{LAB}/replays?name=a.log", raw=log)
        assert st == 500 and out["detail"].startswith("the upload can't be kept: "), out
        st, out, _h = ui_op.post(f"/buses/{LAB}/replays?name=a.log", raw=log)
        assert st == 500 and out["detail"].startswith("The file can’t be kept on the server"), out
    finally:
        os.remove(root)
    print("uploads: empty 400, an unknown format, broken gzip data and cut CSV rows 400, a "
          "full disk 409 (REST, UI), a client gone mid-upload, a large one looked at for "
          "space as it grows then refused, a folder that can't be made 500; none leaves a "
          "file behind  OK")

    # ------------------------------------------------------------ history replays
    st, out, _h = op.post(f"/buses/{LAB}/replays/history", raw=b"[]",
                          headers={"Content-Type": "application/json"})
    assert st == 400 and out["error"] == "invalid_json", out
    st, out, _h = op.post(f"/buses/{OFF}/replays/history", {"from": 1})
    assert st == 409 and out["reason"] == "stopped", out
    st, out, _h = op.get(f"/buses/{LAB}/replays/history/preview?session=abc")
    assert st == 400 and out["error"] == "invalid_parameter" and \
        out["detail"] == "session must be a whole number", out
    st, out, _h = ui_op.get(f"/buses/{LAB}/replays/history/preview?exclude=perhaps")
    assert st == 400 and out["detail"] == "Refused: exclude must be true or false", out
    st, out, _h = op.get(f"/buses/{LAB}/replays/history/preview?from=1&to=1")
    assert st == 400 and out["reason"] == "bad-request", out
    st, out, _h = op.get(f"/buses/{OFF}/replays/history/preview?from=1")
    assert st == 404 and out["reason"] == "not-found" and \
        out["detail"] == "This CAN bus has no traffic history.", out
    print("history replays: no object 400, a stopped bus 409, bad preview parameters 400, "
          "a range that is none 400, a bus without history refused  OK")

    # ------------------------------------------------------------ timelines
    st, out, _h = admin.call("PUT", f"/buses/{LAB}/databases/lab.dbc", raw=DBC.encode())
    assert st == 201, (st, out)
    st, tl, _h = op.post("/timelines", {"buses": [LAB, PEER], "hold_ms": 0})
    assert st == 201, tl
    tid = tl["id"]
    _send(op, PEER, [{"id": "100", "data": "00f40100000000ff"}, {"id": "155", "data": "01"}])

    def rows():
        st, out, _h = op.get(f"/timelines/{tid}/items?after=0&limit=100")
        assert st == 200, out
        return [it for it in out["items"] if it["kind"] == "frame"]
    _until(lambda: len(rows()) >= 4, 10, "the timeline's frames")
    lab = {it["id"]: it for it in rows() if it["source"] == f"can:{LAB}"}
    peer = [it for it in rows() if it["source"] == f"can:{PEER}"]
    assert lab["100"]["decoded"].startswith("Fast: Counter=0"), lab
    assert "decoded" not in lab["155"], "a message the database does not have"
    assert peer and all("decoded" not in it for it in peer), "a bus without a database"
    for q in ("after=abc", "after=-1", "limit=0", "limit=5001"):
        st, out, _h = op.get(f"/timelines/{tid}/items?{q}")
        assert st == 400 and out["error"] == "invalid_parameter", (q, out)
    st, out, _h = ui_op.get(f"/timelines/{tid}/items?limit=x")
    assert st == 400 and out["detail"] == "after must be a sequence number and limit 1 to 5000."
    for q in ("start_ns=abc", "end_ns=-5", "format=xml"):
        st, out, _h = op.get(f"/timelines/{tid}/export?{q}")
        assert st == 400 and out["error"] == "invalid_parameter", (q, out)
    with patched(CanRecordCalls, "_exports", can_record.EXPORTS_MAX):
        st, out, _h = op.get(f"/timelines/{tid}/export?format=csv")
        assert st == 409 and out["reason"] == "busy", out
        st, out, _h = ui_op.get(f"/timelines/{tid}/export")
        assert st == 409 and out["detail"] == "Other exports run now: try again in a moment."
    st, out, _h = op.get(f"/timelines/{tid}/export?format=json&sources=can:{LAB}")
    assert st == 200 and all(it["source"] == f"can:{LAB}" for it in out), out
    st, out, _h = ui_op.delete(f"/timelines/{tid}")        # (an operator, not its owner)
    assert st == 403 and out["reason"] == "not-allowed", out
    st, out, _h = op.delete(f"/timelines/{tid}")
    assert st == 200 and out == {"deleted": tid}, out
    assert op.get(f"/timelines/{tid}")[0] == 404
    print("timelines: only known messages of a bus with a database decoded; bad items / "
          "export parameters 400 (REST, UI), exports busy 409, removed by its owner only  OK")


def _named(data: bytes, name: str):
    import io
    buf = io.BytesIO(data)
    buf.name = name
    return buf


def main():
    t0 = time.monotonic()
    test_query_helpers()
    test_recording_calls()
    print(f"\nPASS: the CAN recordings' calls at their edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
