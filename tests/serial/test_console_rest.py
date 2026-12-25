"""The console's commands, sequences, jobs and file transfers through the REST API
(/api/v1/console) and the commands panel's calls (/api/console), in-process, on mappings
whose serial ports are tests/_device.py devices (a U-Boot-like prompt, an XMODEM receiver):

  * permissions: a viewer (token or session) gets nothing; the shared library is an
    admin's, a mapping's an operator's; a personal library is its account's alone (another
    account and an admin-issued token see none of it), reached by its personal token too;
  * the library is written to config.json at once (not a live change) and audited;
  * running: a sequence with parameters (?wait= answers when it ended, at most 60 s), its
    status, steps and transcript, the audit records; a command; the panel's preview;
  * the writer hold: a TCP client listed in the start dialog's writers; its bytes discarded
    and counted while a sequence runs; a command started meanwhile gets 409 busy with the
    job's id; stop;
  * bulk: one sequence on two mappings with their own values (a table, CSV), a result each;
    a bad row refuses the whole run;
  * jobs refused on a Modbus gateway, a serial-to-serial bridge, a read-only mapping (409
    with the reason; the panel's text in Turkish);
  * a repeating command ends with its user's console; the hooks (start, sent, end);
  * XMODEM upload through the REST API to a device that receives it; the panel's markup.

Run: python3 tests/test_console_rest.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import urllib.parse
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._device import FakeDevice, _fast_pause
from tests.serial.test_console_xmodem import Receiver

from ser2netweb.engine import serial_io, serial_link
from ser2netweb.sequences import engine as engine_mod
from ser2netweb.sequences import hooks
from ser2netweb.sequences import jobs as jobs_mod
from ser2netweb.sequences import library as lib_mod
from ser2netweb.web.auth import hash_password, hash_token

PW = "console-rest-pw-1"
CSRF = "console-rest-csrf"
VIEW_T, OP_T, ADMIN_T, PERSONAL_T = ("s2n_cview", "s2n_cop", "s2n_cadmin", "s2n_cpersonal")
A, B, MB, SB, RO, X = "map_a", "map_b", "map_modbus", "map_bridge", "map_ro", "map_x"


class PromptDevice(FakeDevice):
    """A U-Boot-like console: echo, "=> " after each line; setenv / printenv."""

    def __init__(self):
        super().__init__()
        self.env: dict[str, str] = {}

    async def _serve(self, reader, writer):
        self._ends.append(writer)
        line = b""
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(4096):
                self.heard += data
                for b in data:
                    c = bytes([b])
                    if c == b"\r":
                        writer.write(b"\r\n" + self.run(line.decode()) + b"=> ")
                        line = b""
                    else:
                        line += c
                        writer.write(c)
                await writer.drain()
        with contextlib.suppress(ValueError):
            self._ends.remove(writer)
        writer.close()

    def run(self, line: str) -> bytes:
        parts = line.split()
        if parts[:1] == ["setenv"] and len(parts) >= 3:
            self.env[parts[1]] = " ".join(parts[2:])
            return b""
        if parts[:1] == ["printenv"] and len(parts) == 2:
            return f"{parts[1]}={self.env.get(parts[1], '')}\r\n".encode()
        return b""


class ReceiverDevice(FakeDevice):
    """A device that waits for a file with XMODEM (test_console_xmodem.Receiver)."""

    def __init__(self):
        super().__init__()
        self.rx = None

    async def _serve(self, reader, writer):
        self._ends.append(writer)

        class Out:   # the receiver's answers go to the port
            @staticmethod
            def feed(data):
                writer.write(data)

        self.rx = Receiver(Out, crc=True)
        self.rx.begin()
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(4096):
                self.heard += data
                self.rx.on_bytes(data)
        writer.close()


def token(tid, name, raw, role):
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def config(ports):
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("op2", "operator"),
                          ("view", "viewer"))]

    def m(mid, port, **extra):
        net = {"bind_ip": "127.0.0.1", "port": port, **extra.pop("network", {})}
        return {"id": mid, "name": mid.replace("map_", ""), "serial": {"port": f"/dev/{mid}"},
                "network": net, **extra}

    return {"users": users,
            "api_tokens": [token("00000000000000c1", "monitor", VIEW_T, "viewer"),
                           token("00000000000000c2", "robot", OP_T, "operator"),
                           token("00000000000000c3", "root", ADMIN_T, "admin")],
            "personal_tokens": [{"id": "00000000000000c4", "name": "mine",
                                 "sha256": hash_token(PERSONAL_T), "role": "operator",
                                 "user": "op", "source": "local", "created": time.time(),
                                 "expires": 0}],
            "mappings": [m(A, ports[0]), m(B, ports[1]),
                         m(MB, ports[2], network={"protocol": "modbus"}),
                         {"id": SB, "name": "bridge", "kind": "serialbridge",
                          "serial": {"port": "/dev/sb_a"}, "serial_b": {"port": "/dev/sb_b"}},
                         m(RO, ports[3], network={"read_only": True}), m(X, ports[4])]}


class Client:
    def __init__(self, a: App, token_: str = "", user: str = "", lang: str = "en"):
        self.a = a
        self.ui = not token_
        if token_:
            self.headers = {"Authorization": f"Bearer {token_}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                      f"{cookies(h)['ser2net_session'][0]}; ser2net_lang={lang}",
                            "X-CSRF-Token": CSRF}

    def call(self, method, path, body=None, raw=None, headers=None):
        base = "/api/console" if self.ui else "/api/v1/console"
        st, h, text = self.a.call(method, base + path, json_body=body, raw_body=raw,
                                  headers={**self.headers, **(headers or {})})
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text


def free_ports(n):
    import socket
    out, socks = [], []
    for _ in range(n):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        out.append(s.getsockname()[1])
        socks.append(s)
    for s in socks:
        s.close()
    return out


SEQ = {"kind": "sequence", "name": "Set IP", "echo": True,
       "params": [{"name": "ip", "kind": "ipv4"}, {"name": "tag", "default": "lab"}],
       "steps": [{"type": "send", "text": ""}, {"type": "wait", "text": "=> ", "timeout_s": 3},
                 {"type": "send", "text": "setenv ipaddr {ip}"},
                 {"type": "wait", "text": "=> "},
                 {"type": "send", "text": "setenv tag {tag}"}, {"type": "wait", "text": "=> "},
                 {"type": "send", "text": "printenv ipaddr"},
                 {"type": "verify", "text": "ipaddr={ip}", "timeout_s": 2}]}


def audit(a: App) -> str:
    try:
        with open(a.state.audit_path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def settle(a: App, seconds: float) -> None:
    a.loop.run_until_complete(asyncio.sleep(seconds))


def until(a: App, check, timeout=15.0):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        settle(a, 0.05)


def _bind_failed(a: App, mid: str) -> bool:
    r = a.state.supervisor.get_runner(mid)
    return r is not None and r.status.state == "error" and "bind" in (r.status.last_error or "")


def started(a: App, devices, timeout=15.0) -> bool:
    """Every device opened: True. False when a mapping could not listen on its port:
    another program took it between free_ports() and the bind (the caller starts again on
    other ports)."""
    end = time.monotonic() + timeout
    while not all(d.is_open for d in devices.values()):
        if any(_bind_failed(a, mid) for mid in (A, B, RO, X)):
            return False
        assert time.monotonic() < end, "timed out"
        settle(a, 0.05)
    return True


def test_console_rest():
    for attempt in range(3):
        devices = {f"/dev/{A}": PromptDevice(), f"/dev/{B}": PromptDevice(),
                   f"/dev/{RO}": PromptDevice(), f"/dev/{X}": ReceiverDevice()}
        ports = free_ports(5)

        async def open_any(settings, devices=devices):
            dev = devices.get(settings.port)
            if dev is None:
                raise OSError(2, f"could not open port {settings.port}")
            return await dev.open(settings)

        with App(config(ports)) as a, \
                mock.patch.object(serial_io, "open_serial", open_any), \
                mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
            for d in devices.values():
                a.loop.run_until_complete(d.start())
            a.loop.run_until_complete(a.state.write_config())
            a.loop.run_until_complete(a.state.supervisor.start_all(a.state.config))
            try:
                if not started(a, devices):
                    assert attempt < 2, "a mapping's port was taken by another program, 3 times"
                    print("a mapping's port was taken by another program meanwhile: "
                          "started again on other ports")
                    continue
                _checks(a, devices, ports)
                return
            finally:
                a.loop.run_until_complete(a.state.sequences.stop_all())
                for d in devices.values():
                    a.loop.run_until_complete(d.close())


def _checks(a, devices, ports):
    view, op, admin = Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T)
    personal = Client(a, PERSONAL_T)
    ui_op, ui_op2, ui_admin = Client(a, user="op"), Client(a, user="op2"), Client(a, user="admin")
    ui_view = Client(a, user="view")

    # ---- /info, OpenAPI
    st, h, text = a.call("GET", "/api/v1/info", headers=op.headers)
    info = json.loads(text)
    assert info["api"] == "1.13.0" and "console-sequences" in info["features"], info
    st, h, text = a.call("GET", "/api/v1/openapi.json", headers=op.headers)
    spec = json.loads(text)
    assert "/console/run" in spec["paths"] and "ConsoleJob" in spec["components"]["schemas"]
    run_params = [p["name"] for p in spec["paths"]["/console/run"]["post"]["parameters"]]
    assert run_params == ["wait"], run_params

    # ---- permissions
    for c in (view, ui_view):
        st, body = c.call("GET", "/library")
        assert st == 403, (st, body)
    st, body = view.call("POST", "/run", {"command": {"name": "x", "text": "x"}, "mapping": A})
    assert st == 403, (st, body)
    st, body = op.call("POST", "/library", {"level": "shared", **SEQ})
    assert st == 403 and "admin" in body["detail"], body
    st, body = op.call("POST", "/library", {"level": "personal", **SEQ})
    assert st == 403 and "personal" in body["detail"], body
    st, shared = ui_admin.call("POST", "/library", {"level": "shared", **SEQ})
    assert st == 201 and shared["level"] == "shared" and len(shared["id"]) == 16, shared
    st, mine = ui_op.call("POST", "/library", {"level": "personal", "kind": "command",
                                               "name": "hello", "text": "echo hi"})
    assert st == 201, mine
    st, mapped = op.call("POST", "/library", {"level": "mapping", "mapping": A,
                                              "kind": "command", "name": "reset",
                                              "key": "ctrl-c"})
    assert st == 201 and mapped["mapping"] == A, mapped
    st, lib = ui_op2.call("GET", f"/library?mapping={A}")
    assert st == 200 and lib["personal"] == [] and [i["name"] for i in lib["shared"]] == \
        ["Set IP"] and [i["name"] for i in lib["mapping"]] == ["reset"], lib
    assert lib["may_edit"] == {"shared": False, "mapping": True, "personal": True}, lib
    st, body = ui_op2.call("GET", f"/library/{mine['id']}")
    assert st == 404, "another account's personal command is not there for op2"
    st, body = ui_op2.call("DELETE", f"/library/{mine['id']}")
    assert st == 404
    st, lib = op.call("GET", "/library")
    assert "personal" not in lib and lib["account"] is None, lib
    st, lib = personal.call("GET", "/library")
    assert [i["name"] for i in lib["personal"]] == ["hello"], lib
    st, body = op.call("PUT", f"/library/{shared['id']}", SEQ)
    assert st == 403, body
    st, body = admin.call("PUT", f"/library/{shared['id']}", SEQ)   # an admin's token may
    assert st == 200 and body["level"] == "shared", body
    st, body = op.call("PUT", f"/library/{mapped['id']}", {"kind": "command", "name": "reset2",
                                                            "key": "ctrl-c"})
    assert st == 200 and body["name"] == "reset2" and body["id"] == mapped["id"], body
    st, body = ui_op.call("POST", "/library", {"level": "mapping", "mapping": A,
                                               "name": "bad", "kind": "sequence",
                                               "steps": [{"type": "wait", "regex": "("}]})
    assert st == 400 and body["path"] == "steps[0].regex", body
    # written at once, not a live change
    with open(a.state.store.path, encoding="utf-8") as fh:
        disk = json.load(fh)["console_library"]
    assert disk["shared"][0]["name"] == "Set IP" and disk["users"]["op"][0]["name"] == "hello" \
        and disk["mappings"][A][0]["name"] == "reset2", disk
    assert a.state.live_changes().count == 0
    log = audit(a)
    assert "console_library_add" in log and "api_console_library_update" in log, log[-500:]
    print("library: viewers get nothing; shared by admins, a mapping's by operators, personal "
          "per account (also by its personal token); written to config.json at once  OK")

    # ---- run a sequence; ?wait=
    st, body = ui_op.call("POST", "/preview", {"item": shared["id"], "params": {"ip": "10.1.2.3"},
                                              "mapping": A})
    assert st == 200 and body["steps"][2]["shown"] == "setenv ipaddr 10.1.2.3 ⏎cr", body
    st, body = op.call("POST", "/run?wait=61", {"item": shared["id"], "mapping": A,
                                                "params": {"ip": "10.1.2.3"}})
    assert st == 400 and "60" in body["detail"], body
    st, body = op.call("POST", "/run", {"item": shared["id"], "mapping": A,
                                        "params": {"ip": "10.1.2.300"}})
    assert st == 400 and body["path"] == "params.ip", body
    t0 = time.monotonic()
    st, body = op.call("POST", "/run?wait=20", {"item": shared["id"], "mapping": A,
                                                "params": {"ip": "10.1.2.3"}})
    job = body["job"]
    assert st == 200 and job["state"] == "done", (st, job)
    assert time.monotonic() - t0 < 15
    assert devices[f"/dev/{A}"].env == {"ipaddr": "10.1.2.3", "tag": "lab"}
    assert job["params"] == {"ip": "10.1.2.3", "tag": "lab"} and job["exclusive"]
    assert [s["state"] for s in job["result"]["steps"]] == ["ok"] * 8, job["result"]
    st, text = op.call("GET", f"/jobs/{job['id']}/transcript")
    assert st == 200 and ">> setenv ipaddr 10.1.2.3⏎" in text and "# result: done" in text, text
    log = audit(a)
    assert "api_console_run" in log and f"(job {job['id']}): done" in log, log[-800:]
    # a command
    st, body = ui_op.call("POST", "/run", {"item": mine["id"], "mapping": A})
    assert st == 202 and body["job"]["kind"] == "command", body
    st, body = ui_op.call("GET", f"/jobs/{body['job']['id']}?wait=5")
    assert body["state"] == "done" and "transcript" in body, body
    until(a, lambda: b"echo hi\r" in devices[f"/dev/{A}"].heard)
    print("run: a sequence with parameters (?wait= answers when it ended, over 60 s refused), "
          "its steps, transcript, audit; a command from the panel  OK")

    # ---- the writer hold while a sequence runs
    long_seq = {"name": "slow", "steps": [{"type": "send", "text": "setenv step one"},
                                          {"type": "delay", "seconds": 30},
                                          {"type": "send", "text": "never"}]}

    async def client_writes():
        r, w = await asyncio.open_connection("127.0.0.1", ports[0])
        return r, w

    r, w = a.loop.run_until_complete(client_writes())
    until(a, lambda: a.state.supervisor.status(A)["client_count"] == 1)
    st, writers = ui_op.call("GET", f"/mappings/{A}/writers")
    assert st == 200 and writers["supported"] and writers["writers"][0]["kind"] == "client", \
        writers
    st, body = ui_op.call("POST", "/run", {"sequence": long_seq, "mapping": A})
    held = body["job"]
    until(a, lambda: b"setenv step one" in devices[f"/dev/{A}"].heard)
    w.write(b"client-bytes")
    a.loop.run_until_complete(w.drain())
    settle(a, 0.3)
    st, body = op.call("POST", "/run", {"command": {"name": "x", "text": "x"}, "mapping": A})
    assert st == 409 and body["error"] == "busy" and body["job"] == held["id"], body
    st, writers = op.call("GET", f"/mappings/{A}/writers")
    assert writers["held_by"]["id"] == held["id"], writers
    st, body = ui_op.call("POST", f"/jobs/{held['id']}/stop")
    assert st == 200
    st, body = op.call("GET", f"/jobs/{held['id']}?wait=5")
    assert body["state"] == "stopped" and body["result"]["step"] == 1, body
    assert body["stopped_by"] == "op" and body["discarded"]["bytes"] == len(b"client-bytes"), body
    assert b"client-bytes" not in devices[f"/dev/{A}"].heard and \
        b"never" not in devices[f"/dev/{A}"].heard
    w.close()
    print("hold: the start dialog lists the TCP client; its bytes discarded and counted while "
          "the sequence runs; a command meanwhile: 409 busy with the job's id; stop  OK")

    # ---- bulk: two mappings, each with its own values
    st, body = op.call("POST", "/run?wait=20", {"item": shared["id"], "targets": [
        {"mapping": A, "params": {"ip": "10.0.0.1"}},
        {"mapping": B, "params": {"ip": "10.0.0.2", "tag": "b"}}]})
    assert st == 200 and body["bulk"]["state"] == "done", body
    assert [j["state"] for j in body["bulk"]["jobs"]] == ["done", "done"], body
    assert devices[f"/dev/{A}"].env["ipaddr"] == "10.0.0.1" and \
        devices[f"/dev/{B}"].env == {"ipaddr": "10.0.0.2", "tag": "b"}
    csv_text = "mapping;ip;tag\na;10.0.9.1;x\nmap_b;10.0.9.2;\n"
    st, body = ui_op.call("POST", "/targets", {"item": shared["id"], "csv": csv_text})
    assert st == 200 and body["targets"] == [
        {"mapping": A, "name": "a", "params": {"ip": "10.0.9.1", "tag": "x"}},
        {"mapping": B, "name": "b", "params": {"ip": "10.0.9.2"}}], body
    st, body = op.call("POST", "/run?wait=20", {"item": shared["id"], "csv": csv_text})
    assert st == 200 and devices[f"/dev/{B}"].env == {"ipaddr": "10.0.9.2", "tag": "lab"}, body
    st, body = op.call("POST", "/run", {"item": shared["id"], "targets": [
        {"mapping": A, "params": {"ip": "10.0.0.1"}}, {"mapping": B, "params": {"ip": "nope"}}]})
    assert st == 400 and body["rows"][0]["mapping"] == B, body
    st, body = op.call("POST", "/run", {"item": shared["id"], "csv": "mapping,ip\nzzz,1.2.3.4"})
    assert st == 400 and "zzz" in body["detail"], body
    print("bulk: one sequence on two mappings with their own values (table and CSV), a result "
          "each; a bad row refuses the run  OK")

    # ---- mappings jobs can't run on
    for mid, why in ((MB, "modbus"), (SB, "kind"), (RO, "read_only")):
        st, body = op.call("POST", "/run", {"command": {"name": "x", "text": "x"},
                                            "mapping": mid})
        assert st == 409 and body["reason"] == why, (mid, body)
    tr = Client(a, user="op", lang="tr")
    st, body = tr.call("POST", "/run", {"command": {"name": "x", "text": "x"}, "mapping": MB})
    assert st == 409 and "Modbus geçidi" in body["detail"], body
    st, body = op.call("GET", "/mappings")
    states = {m["id"]: m["reason"] for m in body["mappings"]}
    assert states[A] == "" and states[MB] == "modbus" and states[RO] == "read_only", states
    print("refused on a Modbus gateway, a serial-to-serial bridge, a read-only mapping "
          "(409 with the reason; the panel's text in Turkish)  OK")

    # ---- XMODEM upload to X, whose device waits for a file
    until(a, lambda: devices[f"/dev/{X}"].rx is not None)
    data = bytes(range(256)) * 10
    st, h, text = a.call("POST", f"/api/v1/console/transfers?mapping={X}&protocol=xmodem&"
                                 "name=fw.bin", raw_body=data,
                         headers={**op.headers, "Content-Type": "application/octet-stream"})
    body = json.loads(text)
    assert st == 202 and body["job"]["kind"] == "transfer", (st, body)
    st, body = op.call("GET", f"/transfers/{body['job']['id']}?wait=30")
    assert body["state"] == "done", body
    rx = devices[f"/dev/{X}"].rx
    assert rx.files[0][2][:len(data)] == data and body["progress"]["bytes"] == len(data), body
    assert not any(True for _ in __import__("os").scandir(a.state.sequences.transfers_dir())), \
        "the upload is deleted once sent"
    assert "api_console_transfer_end" in audit(a)
    print("XMODEM upload through the REST API: received whole, progress, the upload deleted, "
          "audited  OK")

    # ---- a repeating command: stopped when its user's console closes; the hooks
    events = []
    hooks.add_listener(events.append)

    def closed(user):   # (routes/console.py calls it on the loop, as a console ends)
        async def call():
            a.state.sequences.console_closed(user, A, lambda: False)
        a.loop.run_until_complete(call())

    try:
        with mock.patch.object(jobs_mod, "CONSOLE_GRACE_S", 0.1):
            st, body = ui_op.call("POST", "/run", {"command": {"name": "poll", "text": "ping",
                                                               "repeat_s": 0.2}, "mapping": A})
            rep = body["job"]
            assert st == 202 and rep["kind"] == "repeat" and not rep["exclusive"], body
            until(a, lambda: devices[f"/dev/{A}"].heard.count(b"ping\r") >= 2)
            closed("op2")   # someone else's
            settle(a, 0.3)
            assert a.state.sequences.get(rep["id"]).running
            closed("op")
            until(a, lambda: a.state.sequences.get(rep["id"]) is None)   # (ended: on disk)
        st, body = op.call("GET", f"/jobs/{rep['id']}")
        assert body["state"] == "done" and body["progress"]["sent"] >= 2, body
        assert body["stopped_by"] == "closing the console", body
    finally:
        hooks.remove_listener(events.append)
    kinds = [(e.kind, e.job["id"]) for e in events]
    assert kinds[0] == ("start", rep["id"]) and kinds[-1] == ("end", rep["id"]), kinds
    assert any(e.kind == "sent" and e.data == b"ping\r" for e in events)
    assert events[-1].result["state"] == "done" and "discarded" in events[-1].result
    print("a repeating command ends a few seconds after its user's console closed (not "
          "another user's); the hooks get start, sent and end  OK")

    # ---- a repeat's limits: a count, a time; out of range refused
    st, body = op.call("POST", "/run?wait=10", {"command": {"name": "tick", "text": "tick",
                                                            "repeat_s": 0.1},
                                                "mapping": A, "repeat_count": 3})
    job = body["job"]
    assert st == 200 and job["state"] == "done" and job["progress"]["sent"] == 3, job
    assert job["result"]["detail"] == "sent 3 times as asked" and job["progress"]["ends_at"]
    t0 = time.monotonic()
    st, body = op.call("POST", "/run?wait=10", {"command": {"name": "tock", "text": "tock",
                                                            "repeat_s": 0.2},
                                                "mapping": A, "repeat_for_s": 1})
    assert st == 200 and body["job"]["result"]["detail"] == "repeated for 1 s as asked", body
    assert time.monotonic() - t0 < 5 and 3 <= body["job"]["progress"]["sent"] <= 6, body
    # a pause that ends early (as one did on a Windows runner) never makes it send faster:
    # each send waits on the monotonic clock until it is due
    real_delay = engine_mod.Session.delay

    async def early(self, seconds):
        await real_delay(self, min(seconds, 0.005))

    t0 = time.monotonic()
    with mock.patch.object(engine_mod.Session, "delay", early):
        st, body = op.call("POST", "/run?wait=10", {"command": {"name": "tack", "text": "tack",
                                                                "repeat_s": 0.2},
                                                    "mapping": A, "repeat_for_s": 1})
    took = time.monotonic() - t0
    sent = body["job"]["progress"]["sent"]
    assert st == 200 and body["job"]["result"]["detail"] == "repeated for 1 s as asked", body
    assert 0.9 <= took < 5 and 1 <= sent <= 6, (took, body)
    for bad in ({"repeat_for_s": 86401}, {"repeat_for_s": 0}, {"repeat_count": 0},
                {"repeat_count": "3"}):
        st, body = op.call("POST", "/run", {"command": {"name": "x", "text": "x",
                                                        "repeat_s": 1}, "mapping": A, **bad})
        assert st == 400 and body["error"] == "invalid", (bad, body)
    print("a repeat ends after the count or the time chosen (default 1 h, at most 24 h); "
          "pauses that end early don't make it send faster  OK")

    # ---- finished jobs on disk: read back, listed after a restart, interrupted ones
    folder = a.state.sequences.store.folder
    names = os.listdir(folder)
    assert f"{held['id']}.json" in " ".join(names) and not any(n.startswith("running-")
                                                                 for n in names), names
    assert held["id"] not in a.state.sequences._jobs, "a finished job leaves memory"
    st, body = op.call("GET", f"/jobs/{held['id']}?transcript=50")
    assert st == 200 and body["state"] == "stopped" and body["result"]["steps"][0]["state"] \
        == "ok" and any(e["kind"] == "sent" and "setenv step one" in e["text"]
                        for e in body["transcript"]), body
    st, text = op.call("GET", f"/jobs/{held['id']}/transcript")
    assert st == 200 and "setenv step one" in text and "# result: stopped" in text, text
    # a job that was running when the process stopped: listed as interrupted after a start
    with open(os.path.join(folder, "running-00000000000000aa.json"), "w") as fh:
        json.dump({"id": "00000000000000aa", "kind": "sequence", "title": "cut",
                   "mapping": A, "mapping_name": "a", "state": "running",
                   "started": time.time() - 5}, fh)
    fresh = jobs_mod.Jobs(a.state)
    a.loop.run_until_complete(fresh.load())
    listed = {j["id"]: j for j in fresh.listing(A)}
    assert listed["00000000000000aa"]["state"] == "interrupted" and held["id"] in listed, \
        sorted(listed)
    print("finished jobs on disk: status, steps and transcript read back; listed again after "
          "a restart, a job left running as interrupted  OK")

    # ---- copying a mapping copies its command list (not the shared or personal ones)
    st, h, _t = a.call("POST", f"/api/mappings/{A}/duplicate", headers=ui_op.headers)
    assert st == 200, (st, _t)
    copy = next(m for m in a.state.config.mappings if m.name == "a (copy)")
    lib = a.state.config.console_library
    assert [i["name"] for i in lib["mappings"][copy.id]] == ["reset2"]
    assert lib["mappings"][copy.id][0]["id"] != lib["mappings"][A][0]["id"]
    with open(a.state.store.path, encoding="utf-8") as fh:
        assert copy.id in json.load(fh)["console_library"]["mappings"]
    print("a copied mapping gets its own copy of the mapping's commands  OK")

    # ---- a catastrophic pattern: refused when saved, without holding up the event loop
    slow = {"level": "mapping", "mapping": A, "kind": "sequence", "name": "slow",
            "params": [{"name": "p", "pattern": "(a+)+b", "default": "a" * 30}],
            "steps": [{"type": "send", "text": "{p}"}]}
    worst = [0.0]

    async def ticker():
        loop = asyncio.get_running_loop()
        last = loop.time()
        for _ in range(400):
            await asyncio.sleep(0.01)
            worst[0] = max(worst[0], loop.time() - last - 0.01)
            last = loop.time()

    async def post_slow():
        try:
            return await a._call("POST", "/api/v1/console/library", None, op.headers,
                                 "127.0.0.1", "127.0.0.1:8080", json_body=slow)
        finally:
            tick.cancel()

    tick = asyncio.ensure_future(ticker(), loop=a.loop)
    st, _h, text = a.loop.run_until_complete(post_slow())
    body = json.loads(text)
    assert st == 400 and body["path"] == "params[0].pattern" and "too slow" in body["detail"], \
        body
    assert worst[0] < 0.3, f"the event loop was held up {worst[0]:.2f} s"
    # a run-time value against a costly pattern of an inline sequence: refused, loop free
    inline = {k: v for k, v in slow.items() if k not in ("level", "mapping")}
    inline["params"] = [{"name": "p", "pattern": "(a+)+b"}]
    st, body = op.call("POST", "/run", {"sequence": inline, "mapping": A,
                                        "params": {"p": "a" * 30}})
    assert st == 400 and body["path"] == "params.p" and "too slow" in body["detail"], body
    print("a catastrophic parameter pattern: refused when saved and at a run, the event loop "
          f"away at most {worst[0] * 1000:.0f} ms  OK")

    # ---- the library's size limits
    big = {"level": "personal", "kind": "sequence", "name": "big",
           "steps": [{"type": "send", "text": "x" * 4000}] * 300}
    st, body = ui_op.call("POST", "/library", big)
    assert st == 413 and body["error"] == "too_large" and "KB" in body["detail"], body
    with mock.patch.object(lib_mod, "LIBRARY_MAX_BYTES", 500):
        st, body = ui_op.call("POST", "/library", {"level": "personal", "kind": "command",
                                                   "name": "one more", "text": "y" * 900})
        assert st == 413 and "in all" in body["detail"], body
    # the dashboard's Copy: a mapping's list that would take the library past its total is
    # not copied (the mapping is, with a warning)
    lib = a.state.config.console_library
    with mock.patch.object(lib_mod, "LIBRARY_MAX_BYTES", lib_mod.library_size(lib) + 10):
        st, h, _t = a.call("POST", f"/api/mappings/{A}/duplicate", headers=ui_op.headers)
    assert st == 200, (st, _t)
    told = json.loads(urllib.parse.unquote(dict(h)["x-notice"]))
    assert told["kind"] == "warn" and "were not copied" in told["text"], told
    copy2 = a.state.config.mappings[-1]
    assert copy2.id != A and copy2.id not in lib.get("mappings", {}), lib.get("mappings")
    # a library over its total (a hand edit, an older release): an edit that makes an item
    # smaller is saved, one that makes it larger is not
    item = lib["mappings"][A][0]
    with mock.patch.object(lib_mod, "LIBRARY_MAX_BYTES", 10):
        st, body = ui_op.call("PUT", f"/library/{item['id']}",
                              {"level": "mapping", "mapping": A, "kind": "command",
                               "name": item["name"], "text": "r"})
        assert st == 200, body
        st, body = ui_op.call("PUT", f"/library/{item['id']}",
                              {"level": "mapping", "mapping": A, "kind": "command",
                               "name": item["name"], "text": "r" * 300})
        assert st == 413 and body["error"] == "too_large", body
    print("library: an item over 1 MB, a library over its total refused (413); a Copy past "
          "the total copies the mapping without its commands; a shrinking edit is saved "
          "even over the total  OK")

    # ---- CSV and query edge cases are answered, not 500
    st, body = op.call("POST", "/targets", {"item": shared["id"],
                                            "csv": "mapping,ip\n\"" + "z" * 140000 + "\",1"})
    assert st == 400 and body["path"] == "csv", (st, body)
    st, body = op.call("GET", f"/jobs/{held['id']}?transcript=%C2%B2")
    assert st == 200, (st, body)
    print("a CSV field over the csv module's limit, a non-ASCII digit: 400 / 200, not 500  OK")

    # ---- a transfer refused before its upload when the line loses bytes
    runner_b = a.state.supervisor.get_runner(B)
    runner_b.serial_instance.xonxoff = True
    try:
        st, h, text = a.call("POST", f"/api/v1/console/transfers?mapping={B}&protocol=xmodem",
                             raw_body=b"x" * 1000,
                             headers={**op.headers, "Content-Type": "application/octet-stream"})
        body = json.loads(text)
        assert st == 409 and body["reason"] == "line", (st, body)
        assert not os.listdir(a.state.sequences.transfers_dir()), "nothing kept of the upload"
    finally:
        runner_b.serial_instance.xonxoff = False
    print("a transfer on a line with XON/XOFF refused before the upload is kept  OK")

    # ---- repeats end with the last console or hex view of their user, open access too
    def started_repeat(client, extra_headers=None):
        st, body = client.call("POST", "/run", {"command": {"name": "beat", "text": "beat",
                                                            "repeat_s": 0.2}, "mapping": A},
                               headers=extra_headers)
        assert st == 202, body
        return body["job"]["id"]

    with mock.patch.object(jobs_mod, "CONSOLE_GRACE_S", 0.1):
        # an open-access visitor (operator role): its console closes
        ui = a.state.config.admin_ui
        ui.require_login, ui.anonymous_role = False, "operator"
        try:
            anon = Client.__new__(Client)
            anon.a, anon.ui = a, True
            anon.headers = {"Cookie": f"ser2net_csrf={CSRF}", "X-CSRF-Token": CSRF}
            jid = started_repeat(anon)
            assert a.state.sequences.get(jid).who.user == "(no login) 127.0.0.1"
            msg = a.websocket(f"/api/mappings/{A}/console")
            assert msg["type"] == "websocket.accept", msg
            until(a, lambda: a.state.sequences.get(jid) is None)
        finally:
            ui.require_login, ui.anonymous_role = True, "viewer"
        st, body = op.call("GET", f"/jobs/{jid}")
        assert body["stopped_by"] == "closing the console", body
        # a signed-in operator whose last view was the hex view
        jid = started_repeat(ui_op)
        msg = a.websocket(f"/api/mappings/{A}/traffic", headers={"Cookie": ui_op.headers["Cookie"]})
        assert msg["type"] == "websocket.accept", msg
        until(a, lambda: a.state.sequences.get(jid) is None)
    print("repeats end when their user's last console (an open-access visitor's too) or hex "
          "view of the mapping closes  OK")

    # ---- the panel's markup
    st, h, page = a.call("GET", f"/api/mappings/{A}/console-view", headers=ui_op.headers)
    assert st == 200 and 'id="console-cmds"' in page and 'data-account="1"' in page, page[:300]
    assert 'data-admin="0"' in page and "data-console-i18n" in page
    st, h, page = a.call("GET", f"/api/mappings/{A}/console-view", headers=ui_view.headers)
    assert st == 200 and "console-cmds" not in page, "no commands panel for a viewer"
    st, h, page = a.call("GET", f"/api/mappings/{MB}/console-view", headers=ui_op.headers)
    assert "console-cmds" not in page, "no commands panel on a Modbus gateway"
    print("the commands panel: on an operator's console of a mapping it types to, not for a "
          "viewer or on a Modbus gateway  OK")


if __name__ == "__main__":
    test_console_rest()
    print("\nPASS: the console's commands, sequences and transfers over REST")
