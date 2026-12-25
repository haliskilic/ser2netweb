"""The console's REST API (/api/v1/console) and the commands panel's calls (/api/console)
where they refuse or fail (ser2netweb/web/routes/console_seq.py), in-process, with no
device behind the mappings; and what the browser's console and hex view send over their
WebSockets (routes/console.py):

  * the library: a level or mapping that doesn't exist, a body that is no JSON object or
    over the size limit, an item that keeps its level, a list that is full, a write of
    config.json that fails (500 save_failed, nothing changed), a change that another one
    overtook, an item deleted while its edit was being checked; GET / DELETE of an item;
    each refusal in English for a token and in the page's language for the panel;
  * runs and previews: no item / an unknown one / an invalid sequence, bad values, a
    command with targets or a CSV, targets that are not a list, a bulk with a duplicate or
    unknown mapping or too many, a bulk on mappings that are not running (each job fails,
    the bulk is read and stopped), ?wait= that is no number;
  * file uploads: several YMODEM files in a multipart form (names cleaned, contents kept),
    a form without a file, an empty file, files over the size limit or too many, a raw body streamed
    in pieces, a nearly full disk (507), a folder that can't be made (500), a job that
    took the port while the file uploaded (409, the upload deleted);
  * a request that reached a handler without a token or a session is refused;
  * the console writes what the browser types (a text frame as UTF-8, a binary frame as
    it is) in the user's name and records it; the hex view (protocol 2) says how much was
    dropped, and ignores what the browser sends;
  * closing the console ends a write that waits for the port, what was typed just before
    still goes out, and only what the port took is recorded; a console opened while its
    mapping restarts; why no BREAK was sent.

Run: python3 tests/serial/test_console_rest_edges.py
"""
from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._server import free_port
from tests.serial.test_console_feed import FakeRunner, FakeSocket, Harness
from tests._server import free_port
from tests.serial.test_console_rest import (ADMIN_T, CSRF, OP_T, A, B, MB, RO, Client, audit,
                                            config)

from starlette.requests import Request
from starlette.responses import JSONResponse

from ser2netweb import storage
from ser2netweb.history.capture import Actor
from ser2netweb.sequences import jobs as jobs_mod
from ser2netweb.sequences import library as lib_mod
from ser2netweb.sequences.jobs import JobRefused, Who
from ser2netweb.web import auth
from ser2netweb.web.routes import console as console_routes
from ser2netweb.web.routes import console_seq

JSON = {"Content-Type": "application/json"}
SEQ_ONE = {"name": "one", "steps": [{"type": "send", "text": "hello"}]}


def library_names(a, level="mapping", key=A):
    return [i["name"] for i in lib_mod.list_of(a.state.config.console_library, level, key)]


def on_disk(a) -> dict:
    with open(a.state.store.path, encoding="utf-8") as fh:
        return json.load(fh).get("console_library") or {}


def anonymous(a) -> Client:
    """An open-access visitor (the operator role, no account)."""
    c = Client.__new__(Client)
    c.a, c.ui = a, True
    c.headers = {"Cookie": f"ser2net_csrf={CSRF}", "X-CSRF-Token": CSRF}
    return c


# ------------------------------------------------------------------ the library
def _library(a, op, admin, ui_op):
    cmd = {"kind": "command", "name": "reset", "text": "reset"}
    # where to keep it: a level that doesn't exist, a mapping that doesn't
    for c, text in ((op, "level must be one of shared, mapping, personal"),
                    (ui_op, "Choose where to keep it: shared, this mapping or personal.")):
        st, body = c.call("POST", "/library", {"level": "nowhere", **cmd})
        assert st == 400 and body == {"error": "validation", "detail": text}, (st, body)
    for c, text in ((op, "no mapping has this id"),
                    (ui_op, "No such mapping (it may have been deleted).")):
        for mapping in ("nope", 5):
            st, body = c.call("POST", "/library", {"level": "mapping", "mapping": mapping,
                                                   **cmd})
            assert st == 404 and body["detail"] == text, (mapping, st, body)
        st, body = c.call("GET", "/library?mapping=nope")
        assert st == 404 and body["detail"] == text, body
    # the panel says who may edit what, in the page's language
    st, body = ui_op.call("POST", "/library", {"level": "shared", **cmd})
    assert st == 403 and body["detail"] == "Only admins edit the shared commands.", body
    ui = a.state.config.admin_ui
    ui.require_login, ui.anonymous_role = False, "operator"
    try:
        st, body = anonymous(a).call("POST", "/library", {"level": "personal", **cmd})
        assert st == 403 and body["detail"] == \
            "Personal commands belong to a signed-in account.", body
    finally:
        ui.require_login, ui.anonymous_role = True, "viewer"
    # a body that is no JSON object; one over the route's limit
    st, body = op.call("POST", "/library", raw=b"[1, 2]", headers=JSON)
    assert st == 400 and body == {"error": "invalid_json", "detail": "object expected"}, body
    st, body = op.call("POST", "/library", raw=b"{", headers=JSON)
    assert st == 400 and body == {"error": "invalid_json"}, body
    huge = json.dumps({"level": "mapping", "mapping": A, "kind": "command", "name": "big",
                       "text": "x" * (console_seq.JSON_BODY_MAX + 10)}).encode()
    st, body = op.call("POST", "/library", raw=huge, headers=JSON)
    assert st == 413, (st, str(body)[:200])
    assert library_names(a) == [], "nothing kept of a refused body"
    print("library: an unknown level or mapping, the panel's refusals in its language, a "
          "body that is no object or too large  OK")

    # an item: read, kept at its level, written to config.json
    st, item = op.call("POST", "/library", {"level": "mapping", "mapping": A, **cmd})
    assert st == 201, item
    st, got = op.call("GET", f"/library/{item['id']}")
    assert st == 200 and got == item and got["level"] == "mapping" and got["mapping"] == A, got
    for c, text in ((op, "an item keeps its level: delete it and add it elsewhere"),
                    (ui_op, "An item keeps where it is kept: delete it and add it again "
                            "elsewhere.")):
        for where in ({"level": "shared"}, {"level": "mapping", "mapping": B}):
            st, body = c.call("PUT", f"/library/{item['id']}", {**where, **cmd})
            assert st == 400 and body["detail"] == text, (where, body)
    st, body = op.call("PUT", f"/library/{item['id']}", raw=b"nope", headers=JSON)
    assert st == 400 and body["error"] == "invalid_json", body
    st, body = op.call("PUT", f"/library/{item['id']}",
                       {"kind": "sequence", "name": "s", "steps": [{"type": "jump"}]})
    assert st == 400 and body["path"] == "steps[0].type", body
    assert on_disk(a)["mappings"][A][0]["text"] == "reset", "unchanged on disk"

    # config.json can't be written: 500, and nothing changed (in memory either)
    full = OSError(errno.ENOSPC, "No space left on device")
    with mock.patch.object(a.state.store, "save", side_effect=full):
        st, body = op.call("POST", "/library", {"level": "mapping", "mapping": A,
                                                "kind": "command", "name": "more",
                                                "text": "more"})
        assert st == 500 and body == {"error": "save_failed", "detail": "Could not save "
                                      "config.json: No space left on device"}, body
        st, body = op.call("PUT", f"/library/{item['id']}", {**cmd, "text": "changed"})
        assert st == 500 and body["error"] == "save_failed", body
        st, body = op.call("DELETE", f"/library/{item['id']}")
        assert st == 500 and body["error"] == "save_failed", body
    assert library_names(a) == ["reset"] and \
        lib_mod.list_of(a.state.config.console_library, "mapping", A)[0]["text"] == "reset"
    # a list that is full; a change that another one overtook (counted again under the lock)
    with mock.patch.object(lib_mod, "ITEMS_PER_LIST_MAX", 1):
        st, body = op.call("POST", "/library", {"level": "mapping", "mapping": A,
                                                "kind": "command", "name": "two",
                                                "text": "2"})
        assert st == 400 and body == {"error": "validation", "detail": "At most 1 commands "
                                      "and sequences can be kept here."}, body
    real = lib_mod.size_problem

    def overtaken(lib, it, *args, **kw):
        return "the library grew meanwhile" if kw.get("counted") else real(lib, it, *args, **kw)

    with mock.patch.object(lib_mod, "size_problem", overtaken):
        st, body = op.call("POST", "/library", {"level": "mapping", "mapping": A,
                                                "kind": "command", "name": "late",
                                                "text": "late"})
        assert st == 400 and body["detail"] == "the library grew meanwhile", body
        st, body = op.call("PUT", f"/library/{item['id']}", {**cmd, "text": "later"})
        assert st == 400 and body["detail"] == "the library grew meanwhile", body
    assert library_names(a) == ["reset"] and \
        lib_mod.list_of(a.state.config.console_library, "mapping", A)[0]["text"] == "reset"
    print("library: an item read and kept at its level; config.json not writable (500, "
          "nothing changed), a full list, a change overtaken by another: refused  OK")

    # an item deleted (by another request) while its edit's expressions were being checked
    st, seq_item = op.call("POST", "/library", {"level": "mapping", "mapping": A,
                                                "kind": "sequence", **SEQ_ONE})
    assert st == 201, seq_item
    deleted = []

    async def check_meanwhile(seq, pool=None):
        deleted.append(await a._call("DELETE", f"/api/v1/console/library/{seq_item['id']}",
                                     None, admin.headers, "127.0.0.1", "127.0.0.1:8080"))

    with mock.patch.object(console_seq, "probe_sequence", check_meanwhile):
        st, body = op.call("PUT", f"/library/{seq_item['id']}",
                           {"kind": "sequence", **SEQ_ONE, "name": "renamed"})
    assert deleted and deleted[0][0] == 200, deleted
    assert st == 400 and body["detail"] == "The item was deleted meanwhile.", body
    assert "renamed" not in library_names(a) and "one" not in library_names(a)
    # delete: only who may edit the level; the item goes from config.json, audited
    st, shared = admin.call("POST", "/library", {"level": "shared", **cmd, "name": "everyone"})
    assert st == 201, shared
    st, body = op.call("DELETE", f"/library/{shared['id']}")
    assert st == 403 and body["detail"] == "the shared library is edited with an admin token"
    st, body = ui_op.call("DELETE", f"/library/{shared['id']}")
    assert st == 403 and body["detail"] == "Only admins edit the shared commands.", body
    st, body = op.call("DELETE", f"/library/{item['id']}")
    assert st == 200 and body == {"deleted": item["id"]}, body
    st, body = op.call("GET", f"/library/{item['id']}")
    assert st == 404 and body["detail"] == "no library item has this id", body
    assert library_names(a) == [] and not on_disk(a).get("mappings", {}).get(A)
    assert [i["name"] for i in on_disk(a)["shared"]] == ["everyone"]
    log = audit(a)
    assert "api_console_library_delete" in log and f"command “reset” ({item['id']}), " \
        "mapping a" in log, log[-600:]
    print("library: an item deleted while its edit was checked is not brought back; delete "
          "by who may edit its level, gone from config.json, audited  OK")


# ------------------------------------------------------------------ runs and previews
def _runs(a, op, ui_op):
    for c, missing, nothing in (
            (op, "no library item has this id",
             "give an item (a library id), a sequence or a command"),
            (ui_op, "No such command or sequence (it may have been deleted).",
             "Choose a command or a sequence.")):
        for path in ("/preview", "/targets", "/run"):
            st, body = c.call("POST", path, {"item": "0" * 16})
            assert st == 404 and body["detail"] == missing, (path, body)
            st, body = c.call("POST", path, {"mapping": A})
            assert st == 400 and body["detail"] == nothing, (path, body)
            st, body = c.call("POST", path, {"sequence": {"name": "s",
                                                          "steps": [{"type": "jump"}]}})
            assert st == 400 and body["path"] == "sequence.steps[0].type", (path, body)
            st, body = c.call("POST", path, raw=b"[]", headers=JSON)
            assert st == 400 and body["error"] == "invalid_json", (path, body)
    ip_seq = {"name": "ip", "params": [{"name": "ip", "kind": "ipv4"}],
              "steps": [{"type": "send", "text": "setenv ipaddr {ip}"}]}
    st, body = op.call("POST", "/preview", {"sequence": ip_seq, "params": {"ip": "10.0.0.300"}})
    assert st == 400 and body["path"] == "params.ip", body
    st, body = op.call("POST", "/preview", {"sequence": ip_seq, "params": {"ip": "10.0.0.3"}})
    assert st == 200 and body["encoding"] == "utf-8" and \
        body["steps"][0]["shown"] == "setenv ipaddr 10.0.0.3 ⏎cr", body
    command = {"name": "c", "text": "x"}
    for c, text in ((op, "a command has no parameters"),
                    (ui_op, "A command has no parameters.")):
        st, body = c.call("POST", "/targets", {"command": command, "csv": "mapping\na"})
        assert st == 400 and body["detail"] == text, body
    for c, text in ((op, "a command runs on one mapping"),
                    (ui_op, "A command runs on one mapping.")):
        for many in ({"targets": [{"mapping": A}]}, {"csv": "mapping\na"}):
            st, body = c.call("POST", "/run", {"command": command, **many})
            assert st == 400 and body["detail"] == text, (many, body)
    for targets in ("a,b", [A], [{"mapping": 5}]):
        st, body = op.call("POST", "/run", {"sequence": SEQ_ONE, "targets": targets})
        assert st == 400 and body["path"] == "targets", (targets, body)
    # a bulk run is checked whole before anything runs
    st, body = op.call("POST", "/run", {"sequence": SEQ_ONE, "targets": []})
    assert st == 400 and body["error"] == "invalid" and body["detail"] == \
        "no mapping to run on", body
    with mock.patch.object(jobs_mod, "BULK_TARGETS_MAX", 2):
        st, body = op.call("POST", "/run", {"sequence": SEQ_ONE, "targets": [
            {"mapping": A}, {"mapping": B}, {"mapping": RO}]})
        assert st == 400 and body["detail"] == "at most 2 mappings at once", body
    st, body = op.call("POST", "/run", {"sequence": SEQ_ONE, "targets": [
        {"mapping": A}, {"mapping": "nope"}, {"mapping": A}]})
    assert st == 400 and body["rows"] == [
        {"row": 1, "mapping": "nope", "error": "no mapping has the id 'nope'"},
        {"row": 2, "mapping": A, "error": "this mapping is listed twice"}], body
    st, body = ui_op.call("POST", "/run", {"sequence": SEQ_ONE, "targets": [{"mapping": "x"}]})
    assert st == 400 and body["detail"] == "Some mappings or values are not right: see the " \
        "rows.", body
    assert not a.state.sequences.listing(), "nothing ran"
    print("runs and previews: no item, an unknown one, an invalid sequence or values, a "
          "command with targets, targets that are no list, a bulk with a duplicate, unknown "
          "or too many mappings: refused before anything runs  OK")

    # a bulk on mappings that are not running: a failed job each; the bulk read and stopped
    st, body = op.call("POST", "/run?wait=5", {"sequence": SEQ_ONE, "targets": [
        {"mapping": A}, {"mapping": B}]})
    bulk = body["bulk"]
    assert st == 200 and bulk["state"] == "done" and bulk["counts"] == {"failed": 2}, body
    for row in bulk["jobs"]:
        assert row["result"]["reason"] == "unsupported" and row["result"]["why"] == \
            "stopped" and row["result"]["detail"] == "the mapping is not running", row
    st, got = op.call("GET", f"/bulks/{bulk['id']}")
    assert st == 200 and got["id"] == bulk["id"] and got["counts"] == {"failed": 2}, got
    st, got = ui_op.call("POST", f"/bulks/{bulk['id']}/stop")
    assert st == 200 and got["state"] == "done", got
    st, body = op.call("POST", "/bulks/0000000000000000/stop")
    assert st == 404, body
    jid = bulk["jobs"][0]["id"]
    for c in (op, ui_op):
        st, body = c.call("GET", f"/jobs/{jid}?wait=soon")
        assert st == 400 and body["detail"] == "wait must be 0 to 60 seconds", body
    st, body = op.call("GET", f"/jobs/{jid}")
    assert st == 200 and body["state"] == "failed" and body["bulk"] == bulk["id"], body
    st, body = op.call("GET", f"/jobs?mapping={B}")
    assert [j["mapping"] for j in body["jobs"]] == [B], body
    assert "api_console_bulk" in audit(a)
    # the mappings a job can run on now (none: they are not running)
    st, body = op.call("GET", "/mappings")
    reasons = {m["id"]: (m["supported"], m["reason"]) for m in body["mappings"]}
    assert reasons[A] == (False, "stopped") and reasons[MB] == (False, "modbus"), reasons
    print("a bulk on mappings that are not running: a failed job each (unsupported: "
          "stopped), the bulk read and stopped; ?wait= that is no number refused  OK")


# ------------------------------------------------------------------ uploads
def multipart(files, fields=()) -> tuple[bytes, str]:
    boundary = "s2n-edges-boundary"
    out = b""
    for name, value in fields:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                f"{value}\r\n").encode()
    for filename, data in files:
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                ).encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def _uploads(a, op, ui_op):
    jobs = a.state.sequences
    folder = jobs.transfers_dir()
    started = []

    def fake_start(mid, protocol, sources, who, *, cleanup=None):
        got = []
        for s in sources:
            with open(s.path, "rb") as fh:
                got.append((s.name, os.path.dirname(s.path), fh.read()))
        started.append((mid, protocol, got, who, cleanup))
        return types.SimpleNamespace(status=lambda: {"id": "f" * 16, "kind": "transfer"})

    def upload(c, query, body, ctype="application/octet-stream"):
        return c.call("POST", f"/transfers?{query}", raw=body, headers={"Content-Type": ctype})

    def left():
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    st, body = op.call("POST", "/transfers?mapping=nope&protocol=xmodem", raw=b"x")
    assert st == 404 and body["detail"] == "no mapping has this id", body
    with mock.patch.object(jobs, "transfer_problem", lambda mid: None), \
            mock.patch.object(jobs, "start_transfer", fake_start):
        # YMODEM: several files of a form, their names cleaned (no folders), a text field
        # left alone
        one, two = os.urandom(3000), b"\x00\x01" * 700
        form, ctype = multipart([("C:\\fw\\boot loader.bin", one), ("../../etc/env.txt", two)],
                                [("note", "not a file")])
        st, body = upload(op, f"mapping={A}&protocol=ymodem", form, ctype)
        assert st == 202 and body["job"]["kind"] == "transfer", (st, body)
        mid, protocol, got, who, cleanup = started.pop()
        assert (mid, protocol, who.rest) == (A, "ymodem", True), (mid, protocol, who)
        assert [(n, d) for n, _f, d in got] == [("boot loader.bin", one), ("env.txt", two)]
        assert all(os.path.samefile(f, folder) for _n, f, _d in got), "kept in the folder"
        assert len(left()) == 2 and any(n.endswith("-boot_loader.bin") for n in left()), left()
        cleanup()
        assert left() == [], "the job's cleanup deletes the uploads"
        # a raw body larger than the write buffer: streamed in pieces, kept whole
        big = os.urandom(300 * 1024)
        st, body = upload(ui_op, f"mapping={A}&protocol=xmodem-1k&name=..%2Fbig.bin", big)
        assert st == 202, body
        _mid, protocol, got, who, cleanup = started.pop()
        assert protocol == "xmodem-1k" and got[0][0] == "big.bin" and got[0][2] == big
        assert not who.rest and who.user == "op"
        cleanup()
        # nothing to send: a form without a file, an empty file
        for c, text in ((op, "no file was sent"), (ui_op, "Choose a file to send.")):
            form, ctype = multipart([], [("note", "x")])
            st, body = upload(c, f"mapping={A}&protocol=ymodem", form, ctype)
            assert st == 400 and body["detail"] == text, body
            form, ctype = multipart([("empty.bin", b"")])
            st, body = upload(c, f"mapping={A}&protocol=xmodem", form, ctype)
            assert st == 400 and body["detail"] == text, body
            st, body = upload(c, f"mapping={A}&protocol=xmodem", b"")
            assert st == 400 and body["detail"] == text, body
        assert left() == [] and not started
        # over the size limit: the files together, one raw body
        with mock.patch.object(console_seq, "FILE_MAX_BYTES", 1000):
            form, ctype = multipart([("a.bin", b"a" * 600), ("b.bin", b"b" * 600)])
            st, body = upload(op, f"mapping={A}&protocol=ymodem", form, ctype)
            assert st == 413 and body == {"error": "too_large",
                                          "detail": "at most 1000 bytes"}, body
            st, body = upload(op, f"mapping={A}&protocol=xmodem", b"z" * 5000)
            assert st == 413, (st, body)
            form, ctype = multipart([("one.bin", b"o" * 5000)])
            st, body = upload(op, f"mapping={A}&protocol=xmodem", form, ctype)
            assert st == 413 and body["error"] == "too_large", body
        # more files than a YMODEM batch takes (the form's limit)
        form, ctype = multipart([(f"f{i}.bin", b"x") for i in range(
            console_seq.UPLOAD_FILES_MAX + 1)])
        st, body = upload(op, f"mapping={A}&protocol=ymodem", form, ctype)
        assert st == 400, (st, body)
        assert left() == [] and not started, "nothing kept of a refused upload"
        # a nearly full disk; a folder that can't be made
        with mock.patch.object(storage, "space", lambda path: (1024, 10 ** 12)):
            st, body = upload(op, f"mapping={A}&protocol=xmodem", b"data")
            assert st == 507 and body["error"] == "low_space" and \
                "almost full" in body["detail"], body
            st, body = upload(ui_op, f"mapping={A}&protocol=xmodem", b"data")
            assert st == 507 and body["detail"].startswith("The disk is almost full: "), body
        if os.path.isdir(folder):
            os.rmdir(folder)            # (empty: every upload was deleted)
        with open(folder, "w") as fh:   # (a file where the folder goes)
            fh.write("in the way")
        try:
            st, body = upload(op, f"mapping={A}&protocol=xmodem", b"data")
            assert st == 500 and body["error"] == "save_failed", body
            st, body = upload(ui_op, f"mapping={A}&protocol=xmodem", b"data")
            assert st == 500 and body["detail"].startswith(
                "The file can’t be kept on the server: "), body
        finally:
            os.remove(folder)
        assert not started
    # a job took the port while the file uploaded: refused (409 with its id), upload deleted
    calls = []

    def taken_meanwhile(mid):
        calls.append(mid)
        if len(calls) > 1:
            raise JobRefused("busy", "sequence “x” (job 1234, op) holds the serial port",
                             job="1234")

    with mock.patch.object(jobs, "transfer_problem", taken_meanwhile):
        st, body = upload(op, f"mapping={A}&protocol=xmodem&name=fw.bin", b"firmware")
    assert st == 409 and body["error"] == "busy" and body["job"] == "1234", body
    assert calls == [A, A] and left() == [], (calls, left())
    print("uploads: YMODEM files of a form (names cleaned), a raw body streamed in pieces; "
          "no file, an empty one, too large, a full disk, no folder, the port taken "
          "meanwhile: refused, nothing kept  OK")


def test_rest_edges():
    with App(config([free_port() for _ in range(5)])) as a:
        a.loop.run_until_complete(a.state.write_config())
        op, admin = Client(a, OP_T), Client(a, ADMIN_T)
        ui_op = Client(a, user="op")
        try:
            _library(a, op, admin, ui_op)
            _runs(a, op, ui_op)
            _uploads(a, op, ui_op)
        finally:
            a.loop.run_until_complete(a.state.sequences.stop_all())


def test_no_token_no_session():
    """Behind the gates every handler has a token or a session; one that reached it
    without is refused, not run as anyone."""
    scope = {"type": "http", "method": "POST", "path": "/api/v1/console/run",
             "raw_path": b"/api/v1/console/run", "root_path": "", "query_string": b"",
             "headers": [], "client": ("10.0.0.7", 5000), "server": ("127.0.0.1", 8080)}
    request = Request(scope)
    who = console_seq.who_of_token(request)
    assert who == Who("api-token", "viewer", "api-token", "10.0.0.7", True), who
    assert who.actor == Actor("api-token", "token"), who.actor
    ran = []

    async def handler(req, w):
        ran.append(w)
        return JSONResponse({"ran": True})

    async def call(endpoint):
        return await endpoint(request)

    resp = asyncio.run(call(console_seq._api_endpoint(handler, "operator")))
    assert resp.status_code == 403 and json.loads(resp.body) == {
        "error": "forbidden", "detail": "an operator or admin token is needed"}, resp.body
    assert console_seq.job_user(request) == "" and console_seq.who_of_session(request) is None
    ctx = types.SimpleNamespace(require_role=lambda req, role: None)
    resp = asyncio.run(call(console_seq._ui_endpoint(ctx, handler, "operator")))
    assert resp.status_code == 401 and json.loads(resp.body) == {"error": "unauthorized"}
    assert ran == [], "the handler never ran"
    print("a request without a token acts as a viewer (403); one without a session gets 401; "
          "the handler doesn't run  OK")


# ------------------------------------------------------------------ the WebSockets
class Typing(FakeSocket):
    """A browser that sends these messages, then waits until it leaves."""

    def __init__(self, *args, messages=(), **kw):
        super().__init__(*args, **kw)
        self.messages = list(messages)
        self.taken = 0

    async def receive(self):
        if self.messages:
            self.taken += 1
            return self.messages.pop(0)
        return await super().receive()


class Port(FakeRunner):
    """A running mapping whose port takes what is written (and who wrote it); `flood`: the
    device's traffic that is there before a hex view's first look."""

    def __init__(self, flood=0):
        super().__init__()
        self.flood = flood

    async def serial_write(self, data, source="", sid=0, hold=None):
        self.written.append((bytes(data), source))
        return True

    def add_traffic_monitor(self, mon):
        super().add_traffic_monitor(mon)
        for _ in range(self.flood // 65536):
            mon.feed_traffic(0, b"\xaa" * 65536)


async def until(check, timeout=10.0):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


def test_console_and_hex_view_messages():
    async def run():
        h = Harness()
        writes = []
        h.state.console_writes = types.SimpleNamespace(add=lambda *a: writes.append(a))
        port = h.runners["m1"] = Port()
        sock = Typing("m1", h.socket().cookies[auth.SESSION_COOKIE],
                      messages=[{"type": "websocket.receive", "text": "héllo\r"},
                                {"type": "websocket.receive", "bytes": b"\x03"},
                                {"type": "websocket.receive"}])
        task = asyncio.ensure_future(h.console(sock))
        await until(lambda: len(port.written) == 2 and sock.taken == 3)
        sock.leave()
        await asyncio.wait_for(task, 10)
        assert [d for d, _s in port.written] == ["héllo\r".encode(), b"\x03"], port.written
        assert port.written[0][1] == "web console admin (127.0.0.1)", port.written
        assert len(writes) == 1 and writes[0][2:] == ("console_close", "M1 (8 bytes written)")
        assert any("console closed (127.0.0.1; 8 bytes written)" in line for line in h.logs)
        # the hex view, protocol 2: how much was dropped before what comes; what the
        # browser sends is ignored
        h2 = Harness()
        port2 = h2.runners["m1"] = Port(flood=2 * console_routes.FEED_MAX_BYTES)
        sock2 = Typing("m1", h2.socket().cookies[auth.SESSION_COOKIE],
                       messages=[{"type": "websocket.receive", "text": "type this"}])
        sock2.query_params = {"v": "2"}
        sock2.url = types.SimpleNamespace(path="/api/mappings/m1/traffic")
        task = asyncio.ensure_future(h2.traffic(sock2))
        await until(lambda: sock2.taken == 1 and len(sock2.frames) >= 2)
        sock2.leave()
        await asyncio.wait_for(task, 10)
        assert sock2.frames[0] == {"dropped": console_routes.FEED_MAX_BYTES}, sock2.frames[0]
        assert isinstance(sock2.frames[1], bytes) and sock2.frames[1][0] == 0, "a record"
        assert port2.written == [], "the hex view writes nothing"
        assert sock2.closed == (1000, ""), sock2.closed
    asyncio.run(asyncio.wait_for(run(), 30))
    print("console: a text frame written as UTF-8, a binary one as it is, in the user's name, "
          "recorded; hex view (protocol 2): what was dropped is said first, what the browser "
          "sends is ignored  OK")


class Stuck(Port):
    """A mapping whose device takes nothing: a write waits for the port."""

    async def serial_write(self, data, source="", sid=0, hold=None):
        self.written.append((bytes(data), source))
        await asyncio.Event().wait()


class Closed(Port):
    """A mapping whose port is not open: what is written is dropped."""

    async def serial_write(self, data, source="", sid=0, hold=None):
        self.written.append((bytes(data), source))
        return False


def typing(h, *texts):
    sock = Typing("m1", h.socket().cookies[auth.SESSION_COOKIE],
                  messages=[{"type": "websocket.receive", "text": t} for t in texts])
    sock.query_params = {"v": "2"}
    return sock


def test_typing_and_closing():
    async def run():
        h, writes = Harness(), []
        h.state.console_writes = types.SimpleNamespace(add=lambda *a: writes.append(a[3]))
        # a large paste into a port that takes nothing: closing the console ends it, and the
        # closed consoles are not counted any more (one more opens)
        port = h.runners["m1"] = Stuck()
        for _ in range(console_routes.VIEWERS_PER_USER + 1):
            sock = typing(h, "x" * 100_000)
            task = asyncio.ensure_future(h.console(sock))
            await until(lambda s=sock: s.taken == 1 or s.closed)
            assert sock.closed is None, sock.closed
            sock.leave()
            await asyncio.wait_for(task, 10)
        assert not port.monitors, port.monitors
        sizes = {len(d) for d, _s in port.written}
        assert sizes == {console_routes.TYPED_PIECE_BYTES}, sizes
        assert writes == ["M1 (4096 bytes written)"] * len(writes), writes
        # what was typed right before the close still goes out, whole and in order
        port = h.runners["m1"] = Port()
        text = "".join(f"{i:07d}\n" for i in range(5000))
        sock = typing(h, text, "reboot\r")
        sock.leave()
        await asyncio.wait_for(h.console(sock), 10)
        got = b"".join(d for d, _s in port.written).decode()
        assert got == text + "reboot\r", (len(got), got[-20:])
        # past the limit no more is read from the browser until the port took some
        port = h.runners["m1"] = Stuck()
        sock = typing(h, *["y" * (console_routes.TYPED_MAX_BYTES // 2)] * 6)
        task = asyncio.ensure_future(h.console(sock))
        await until(lambda: sock.taken == 4)
        await asyncio.sleep(0.1)
        assert sock.taken == 4, sock.taken
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # ... and a port that takes nothing for STALL_S ends the console (its close would not
        # be seen any more)
        with mock.patch.object(console_routes, "STALL_S", 0.3):
            port = h.runners["m1"] = Stuck()
            sock = typing(h, *["y" * (console_routes.TYPED_MAX_BYTES // 2)] * 6)
            await asyncio.wait_for(h.console(sock), 10)
            assert sock.closed[0] == 4005 and not port.monitors, sock.closed

        # a port that fails while a write waits (Windows): the console stays
        class Fails(Port):
            async def serial_write(self, data, source="", sid=0, hold=None):
                await super().serial_write(data, source)
                if len(self.written) == 1:
                    raise OSError("the port failed")
                return True

        port = h.runners["m1"] = Fails()
        sock = typing(h, "one", "two")
        task = asyncio.ensure_future(h.console(sock))
        await until(lambda: len(port.written) == 2 or task.done())
        assert not task.done() and sock.closed is None, sock.closed
        sock.leave()
        await asyncio.wait_for(task, 10)
        # a port that is not open took nothing: nothing "written" in the log or the audit
        del writes[:], h.logs[:]
        port = h.runners["m1"] = Closed()
        sock = typing(h, "reboot\r")
        sock.leave()
        await asyncio.wait_for(h.console(sock), 10)
        assert port.written and writes == [], writes
        assert not any("written" in line for line in h.logs), h.logs
    asyncio.run(asyncio.wait_for(run(), 60))
    print("console: closing it ends a write that waits for the port; what was typed just "
          "before goes out; only what the port took is recorded  OK")


def test_viewer_while_the_mapping_restarts():
    async def run():
        h = Harness()
        h.state.console_writes = types.SimpleNamespace(add=lambda *a: None)
        runner = h.runners.pop("m1")   # (Supervisor: its old runner is stopping)
        sock = typing(h)
        task = asyncio.ensure_future(h.console(sock))
        await until(lambda: sock.accepted)
        await asyncio.sleep(0.2)
        assert sock.closed is None, sock.closed
        h.runners["m1"] = runner
        await until(lambda: runner.monitors or sock.closed)
        assert sock.closed is None, sock.closed
        sock.leave()
        await asyncio.wait_for(task, 10)
        # not there in time: a code the page tries again after, not "no longer exists"
        del h.runners["m1"]
        with mock.patch.object(console_routes, "RESTART_WAIT_S", 0.2):
            for handler in (h.console, h.traffic):
                sock = typing(h)
                await asyncio.wait_for(handler(sock), 10)
                assert sock.closed == (4001, "mapping stopped or restarted"), sock.closed
    asyncio.run(asyncio.wait_for(run(), 60))
    print("a console opened while its mapping restarts waits for it, else 4001  OK")


def test_break_refusals():
    with App(config([free_port() for _ in range(5)])) as a:
        op = Client(a, user="op")

        def press():
            st, _h, text = a.call("POST", f"/api/mappings/{A}/break", headers=op.headers)
            return st, text
        with mock.patch.object(a.state.supervisor, "get_runner", lambda mid: None):
            st, text = press()
        assert st == 409 and "is not open" in text, (st, text)   # (it is being restarted)

        async def refused(*_a, **_k):
            return False
        busy = types.SimpleNamespace(send_break=refused, writer_hold=types.SimpleNamespace(
            label="sequence “x” (job 1, op)"))
        with mock.patch.object(a.state.supervisor, "get_runner", lambda mid: busy):
            st, text = press()
        assert st == 409 and text == ("Another job holds the serial port: sequence “x” "
                                      "(job 1, op)"), (st, text)
    print("BREAK: a job that holds the port is named; a restarting mapping is not open  OK")


def main():
    test_no_token_no_session()
    test_typing_and_closing()
    test_viewer_while_the_mapping_restarts()
    test_break_refusals()
    test_console_and_hex_view_messages()
    test_rest_edges()
    print("\nPASS: console REST edges")


if __name__ == "__main__":
    main()
