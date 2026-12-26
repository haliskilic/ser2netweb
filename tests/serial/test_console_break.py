"""The web console's serial BREAK: POST /api/mappings/{mid}/break (a real server).

  - an operator gets 204 on a mapping whose port is open: the BREAK is sent (the mapping's
    log says so, with who sent it) and audited as mapping_break;
  - refused, with nothing sent or audited: a viewer (requires the operator role), no
    X-CSRF-Token header, a read-only mapping (400), a Modbus gateway (400), a mapping
    whose port is not open (409), a mapping that doesn't exist (404);
  - the console panel has the Send BREAK button where the console is interactive (an
    operator's, not read-only, not a Modbus gateway), the answer's X-Notice says it was
    sent (the dashboard's feedback area shows it; a refusal's text too).
(3.13.0) Its length, repeating it and SysRq:
  - on a stand-in port: options.break_ms (250 by default, limited to 50-3000 with a note, kept
    by an older form) for a client's BREAK, another length for one call or a sequence's step;
  - POST .../break with how=long, repeat (one job per user, stop ends it, so does the console's
    end), sysrq (BREAK and the key alone on the port); the menu's items; what is audited;
  - POST /api/v1/mappings/{mid}/break: no body, ms, repeat_for_s, sysrq, every refusal.
The serial ports are pseudo-terminals (POSIX; skipped on Windows), on which the break
ioctl does nothing but succeed.

Run: python3 tests/serial/test_console_break.py
"""
import asyncio
import json
import os
import select
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port
from tests._slowport import SlowPort, running

from ser2netweb.config import MappingConfig
from ser2netweb.sequences import port as seqport
from ser2netweb.sequences.engine import SequenceRun, Session
from ser2netweb.sequences.model import SequenceError, compile_sequence, parse_command, parse_sequence
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.routes.forms import _build_mapping_dict, _preserve_unmanaged_fields

try:
    import tty
except ImportError:   # (Windows: no pseudo-terminals either)
    tty = None

PW = "break-pass-1"


def _drain(fd, stop):
    """Read what is sent until `stop`: ended before `fd` is closed, or it would read from the
    next test's terminal, which gets the same number."""
    while not stop.is_set():
        try:
            if select.select([fd], [], [], 0.1)[0] and not os.read(fd, 4096):
                return
        except OSError:
            return


def _mapping(mid, name, port, **network):
    return {"id": mid, "name": name, "enabled": True, "serial": {"port": port},
            "network": {"mode": "server", "protocol": "telnet", "bind_ip": "127.0.0.1",
                        "port": free_port(), **network}}


def _wait(check, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return check()


def test_console_break():
    if not hasattr(os, "openpty"):
        print("SKIP: no pseudo-terminals on this platform")
        return
    ptys = [os.openpty() for _ in range(2)]
    stop = threading.Event()
    readers = [threading.Thread(target=_drain, args=(master, stop), daemon=True) for master, _ in ptys]
    for t in readers:
        t.start()
    users = [{"username": name, "password_hash": hash_password(PW), "role": role,
              "pwd_version": 1}
             for name, role in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    maps = [_mapping("open00000001", "Console", os.ttyname(ptys[0][1])),
            _mapping("ro0000000001", "Tap", os.ttyname(ptys[1][1]), read_only=True),
            _mapping("gone00000001", "Gone", "/dev/ttyNOPE-break"),
            _mapping("modbus000001", "Bus", "/dev/ttyNOPE-bus", protocol="modbus")]
    try:
        with Server({"users": users, "mappings": maps}) as srv:
            op, view = Browser(srv.base), Browser(srv.base)
            op.login("op", PW)
            view.login("view", PW)
            assert _wait(lambda: "serial open: " + maps[0]["serial"]["port"] in srv.output()
                         and "serial open: " + maps[1]["serial"]["port"] in srv.output()), \
                srv.output()[-2000:]

            def has_button(b, mid):
                page = b.get(f"/api/mappings/{mid}/console-view")[2]
                return f'hx-post="/api/mappings/{mid}/break"' in page and "Send BREAK" in page
            assert has_button(op, "open00000001"), "an operator's interactive console"
            assert not has_button(view, "open00000001"), "a viewer's console is read-only"
            assert not has_button(op, "ro0000000001") and not has_button(op, "modbus000001")

            st, h, body = op.post("/api/mappings/open00000001/break", htmx=True)
            assert st == 204, (st, body)
            note = json.loads(urllib.parse.unquote(h["X-Notice"]))
            assert note == {"kind": "ok", "text": "A serial BREAK was sent on “Console”."}, note
            assert _wait(lambda: "serial BREAK sent (web console, op)" in srv.output()), \
                srv.output()[-2000:]

            st, _h, body = view.post("/api/mappings/open00000001/break", htmx=True)
            assert st == 403 and "requires the operator role" in body, (st, body)
            try:  # no X-CSRF-Token header: refused by the gate
                op.op.open(urllib.request.Request(srv.base + "/api/mappings/open00000001/break",
                                                  data=b"", method="POST"), timeout=10)
                raise AssertionError("a POST without the CSRF header was taken")
            except urllib.error.HTTPError as e:
                assert e.code == 403, e.code
            for mid, code, text in (("ro0000000001", 400, "read-only"),
                                    ("modbus000001", 400, "can't be sent on this mapping"),
                                    ("gone00000001", 409, "serial port is not open"),
                                    ("nope00000001", 404, "not found")):
                st, _h, body = op.post(f"/api/mappings/{mid}/break", htmx=True)
                assert st == code and text in body, (mid, st, body)

            with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
                records = [ln.split("\t") for ln in fh if "\tmapping_break\t" in ln]
            assert len(records) == 1, "only the BREAK that was sent is audited"
            assert [f.strip() for f in records[0][2:]] == ["mapping_break", "Console", "op"], \
                records
    finally:
        stop.set()
        for t in readers:
            t.join()
        for master, slave in ptys:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass
    print("console BREAK: 204 and audited for an operator; refused for a viewer, without "
          "CSRF, read-only, Modbus, port not open, unknown mapping  OK")


def test_length():
    async def run():
        port = SlowPort()
        m = MappingConfig.from_dict({**_mapping("m1", "M", "/dev/fake"), "options": {"break_ms": 80}})
        async with running(m, port, []) as runner:
            while not port.opens:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            held, on = [], [0.0]

            class Watched(type(port.serial)):
                def __setattr__(self, name, value):
                    if name == "break_condition":
                        if value:
                            on[0] = time.monotonic()
                        else:
                            held.append((time.monotonic() - on[0]) * 1000)
                    super().__setattr__(name, value)
            object.__setattr__(port.serial, "__class__", Watched)
            assert await runner.send_break("client") and await runner.send_break("client", ms=300)
            seq = parse_sequence({"name": "s", "steps": [{"type": "send", "key": "break", "ms": 200},
                                                         {"type": "send", "key": "break"}]})
            assert seq.to_dict()["steps"][0] == {"type": "send", "key": "break", "ms": 200}
            async with seqport.attach(runner, "job") as at:
                res = await SequenceRun(Session(at.link, at.inbox), compile_sequence(seq, {})).run()
            assert res.state == "done", res.to_dict()
            for got, want in zip(held, (80, 300, 200, 80), strict=True):
                assert want - 20 <= got < want + 400, held
    asyncio.run(run())
    for bad in ({"text": "x", "ms": 100}, {"key": "break", "ms": 10}, {"key": "break", "ms": 3001}):
        try:
            parse_command({"name": "c", **bad})
        except SequenceError:
            continue
        raise AssertionError(bad)
    assert parse_command({"name": "c", "key": "break", "ms": 500}).to_dict()["ms"] == 500
    for value, used in ((None, 250), (500, 500), (1, 50), (9999, 3000)):
        m = MappingConfig.from_dict({"name": "n", "options": {} if value is None else {"break_ms": value}})
        assert m.options.break_ms == used, (value, m.options.break_ms)
        assert bool([n for n in m.input_notes if n.warning]) == (value not in (None, used)), value
    form = {"name": "n", "network_mode": "server", "network_protocol": "raw"}
    assert _build_mapping_dict({**form, "opt_break_ms": "700"}, strict=True)["options"]["break_ms"] == 700
    stored = MappingConfig.from_dict({"name": "n", "options": {"break_ms": 700}})
    edited = MappingConfig.from_dict(_build_mapping_dict(form, strict=False))
    _preserve_unmanaged_fields(edited, stored, form)
    assert edited.options.break_ms == 700, "an older peer's edit lost it"
    print("BREAK length: the mapping's, a call's, a sequence step's; its limits  OK")


def _api(srv, mid, body=None, token="op-" + "t" * 30, path="break"):
    req = urllib.request.Request(f"{srv.base}/api/v1/mappings/{mid}/{path}", method="POST",
                                 data=b"" if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_repeat_and_sysrq():
    if not hasattr(os, "openpty"):
        print("SKIP: no pseudo-terminals on this platform")
        return
    master, slave = os.openpty()
    tty.setraw(slave)
    heard, stop = bytearray(), threading.Event()

    def listen():
        while not stop.is_set():
            try:
                if select.select([master], [], [], 0.1)[0]:
                    heard.extend(os.read(master, 4096))
            except OSError:
                return
    listener = threading.Thread(target=listen, daemon=True)
    listener.start()
    token = {"op-" + "t" * 30: "operator", "view-" + "t" * 30: "viewer"}
    conf = {"users": [{"username": n, "password_hash": hash_password(PW), "role": "operator",
                       "pwd_version": 1} for n in ("op", "ann")],
            "api_tokens": [{"id": f"{i:016x}", "name": r, "sha256": hash_token(t), "role": r, "created": 1}
                           for i, (t, r) in enumerate(token.items(), 1)],
            "mappings": [{**_mapping("open00000001", "Con <1>", os.ttyname(slave)), "options": {"break_ms": 60}},
                         _mapping("ro0000000001", "Tap", "/dev/ttyNOPE-ro", read_only=True),
                         _mapping("gone00000001", "Gone", "/dev/ttyNOPE-gone")]}
    try:
        with Server(conf) as srv:
            op, ann = Browser(srv.base), Browser(srv.base)
            op.login("op", PW)
            ann.login("ann", PW)
            assert _wait(lambda: "serial open: " + os.ttyname(slave) in srv.output()), srv.output()[-1500:]
            url = "/api/mappings/open00000001/break"

            def jobs():
                return [j for j in json.loads(op.get("/api/console/jobs?mapping=open00000001")[2])["jobs"]
                        if j["state"] == "running"]

            def said(h):
                return json.loads(urllib.parse.unquote(h["X-Notice"]))["text"]
            page = op.get(url)[2]
            assert 'id="console-break-repeat"' in page and 'id="console-break-stop"' not in page
            assert page.count("hx-confirm=") == 6 and "“Con &lt;1&gt;”" in page, page[:800]
            st, h, body = op.post(url, {"how": "long"}, htmx=True)
            assert st == 204 and "was sent" in said(h), (st, body)
            # repeated: one job per user, in the menu, ended by Stop
            for _ in range(2):
                st, h, body = op.post(url, {"how": "repeat"}, htmx=True)
                assert st == 204 and "every second" in said(h), (st, body)
            assert len(jobs()) == 1 and jobs()[0]["progress"]["ends_at"] - time.time() <= 61, jobs()
            assert 'id="console-break-stop"' in op.get(url)[2] and 'id="console-break-repeat"' in ann.get(url)[2]
            assert ann.post(url, {"how": "stop"}, htmx=True)[0] == 204 and len(jobs()) == 1, "another user's"
            assert _wait(lambda: jobs()[0]["progress"]["sent"] >= 2), jobs()
            assert op.post(url, {"how": "stop"}, htmx=True)[0] == 204
            assert _wait(lambda: not jobs()), jobs()
            # SysRq: the key arrives after the BREAK, nothing else
            heard.clear()
            st, h, body = op.post(url, {"how": "sysrq", "key": "s"}, htmx=True)
            assert st == 204 and "SysRq “s”" in said(h), (st, body)
            assert _wait(lambda: heard) and bytes(heard) == b"s", heard
            for key in ("", "ss", "S", "é", "\n"):
                assert op.post(url, {"how": "sysrq", "key": key}, htmx=True)[0] == 400, key
            st, _h, body = op.post("/api/mappings/gone00000001/break", {"how": "sysrq", "key": "s"}, htmx=True)
            assert st == 409 and "not open" in body, (st, body)
            # the REST API
            mid = "open00000001"
            assert _api(srv, mid) == (200, {"sent": True, "ms": 60})
            assert _api(srv, mid, {"ms": 100}) == (200, {"sent": True, "ms": 100})
            assert _api(srv, mid, {}, token="view-" + "t" * 30)[0] == 403
            heard.clear()
            st, got = _api(srv, mid, {"sysrq": "h", "ms": 100})
            assert st == 200 and got["job"]["state"] == "done" and _wait(lambda: heard) and bytes(heard) == b"h", (got, heard)
            st, got = _api(srv, mid, {"repeat_for_s": 1})
            assert st == 202 and got["job"]["kind"] == "repeat", got
            assert _wait(lambda: not jobs()), "a repeat outlives its time"
            for body in ({"ms": 10}, {"ms": "x"}, {"repeat_for_s": 61}, {"sysrq": "B"}, {"x": 1},
                         {"sysrq": "s", "repeat_for_s": 5}, []):
                assert _api(srv, mid, body)[0] == 400, body
            for m, code, err in (("ro0000000001", 409, "unsupported"), ("gone00000001", 409, "port"), ("nope", 404, "not_found")):
                for body in ({}, {"sysrq": "s"}):
                    st, got = _api(srv, m, body)
                    assert (st, got["error"]) == (code, err), (m, body, st, got)
            # refused while a job holds the port
            req = urllib.request.Request(srv.base + "/api/v1/console/run", method="POST", data=json.dumps(
                {"mapping": mid, "sequence": {"name": "w", "steps": [{"type": "delay", "seconds": 60}]}}).encode(),
                headers={"Authorization": "Bearer op-" + "t" * 30})
            with urllib.request.urlopen(req, timeout=20) as r:
                holder = json.loads(r.read())["job"]["id"]
            for body in ({}, {"sysrq": "s"}, {"repeat_for_s": 5}):
                st, got = _api(srv, mid, body)
                assert (st, got["error"], got["job"]) == (409, "busy", holder), (body, st, got)
            for fields in ({}, {"how": "sysrq", "key": "s"}, {"how": "repeat"}):
                st, _h, body = op.post(url, fields, htmx=True)
                assert st == 409 and "holds the serial port" in body, (fields, st, body)
            with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
                details = [ln.split("\t")[3].strip() for ln in fh if "mapping_break" in ln]
            assert details[:3] == ["Con <1> (1000 ms)", "Con <1> (repeated)", "Con <1> (SysRq s)"], details
            assert "Con <1> (60 ms)" in details, details
            assert sum("(SysRq h, job " in d for d in details) == 1, details
            assert not [d for d in details if not d.startswith("Con <1>")], "recorded, but nothing was sent"
    finally:
        stop.set()
        listener.join()
        os.close(slave)
        os.close(master)
    print("BREAK menu and REST: long, repeated until stopped, SysRq, refusals, audit  OK")


def test_sysrq_ended():
    """What the console and the REST API say of a SysRq that is stopped (before its BREAK,
    during it) or takes longer than the call waits (1 s here); the audit log has each BREAK
    that went on the line, once."""
    if not hasattr(os, "openpty"):
        print("SKIP: no pseudo-terminals on this platform")
        return
    master, slave = os.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)

    def heard():
        try:
            return os.read(master, 100)
        except BlockingIOError:
            return b""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with tempfile.TemporaryDirectory() as tmp:
        script = os.path.join(tmp, "short_wait.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(f"""import runpy, sys
sys.path[0] = {root!r}
sys.path.insert(1, {os.path.join(root, "lib")!r})
from ser2netweb.web.routes import console, line_calls
console.SYSRQ_WAIT_S = line_calls.SYSRQ_WAIT_S = 1.0
sys.argv[0] = {os.path.join(root, "ser2netweb.py")!r}
runpy.run_path(sys.argv[0], run_name="__main__")
""")
        token = "op-" + "t" * 30
        conf = {"users": [{"username": n, "password_hash": hash_password(PW), "role": "operator",
                           "pwd_version": 1} for n in ("op", "ann")],
                "api_tokens": [{"id": f"{1:016x}", "name": "op", "sha256": hash_token(token),
                                "role": "operator", "created": 1}],
                "mappings": [{**_mapping("open00000001", "Con", os.ttyname(slave)), "options": {"break_ms": 1600}}]}
        try:
            with Server(conf, script=script) as srv:
                op, ann = Browser(srv.base), Browser(srv.base)
                op.login("op", PW)
                ann.login("ann", PW)
                assert _wait(lambda: "serial open: " + os.ttyname(slave) in srv.output()), srv.output()[-1500:]
                url = "/api/mappings/open00000001/break"

                def running_jobs():
                    return [j for j in json.loads(ann.get("/api/console/jobs?mapping=open00000001")[2])["jobs"]
                            if j["state"] not in ("done", "failed", "stopped")]

                def audited():
                    with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
                        return [ln.split("\t")[3].strip() for ln in fh if "mapping_break" in ln]

                def web():
                    st, h, body = op.post(url, {"how": "sysrq", "key": "b"}, htmx=True)
                    return st, json.loads(urllib.parse.unquote(h["X-Notice"]))["text"] if st == 204 else body

                def rest():
                    st, got = _api(srv, "open00000001", {"sysrq": "b"}, token=token)
                    return st, json.dumps(got)

                def during(call, stop=True):
                    out = []
                    t = threading.Thread(target=lambda: out.append(call()))
                    t.start()
                    time.sleep(0.4)
                    if stop:
                        (job,) = running_jobs()
                        assert ann.post(f"/api/console/jobs/{job['id']}/stop", {}, htmx=True)[0] in (200, 204)
                    t.join()
                    return out[0]
                for call in (web, rest):
                    n = len(audited())
                    # stopped while it waits for another BREAK: nothing went out for it
                    other = threading.Thread(target=lambda: ann.post(url, {}, htmx=True))
                    other.start()
                    time.sleep(0.4)
                    st, said = during(call)
                    other.join()
                    assert st == 409 and "stopped" in said and "were sent" not in said, (st, said)
                    assert audited()[n:] == ["Con"], audited()[n:]
                    # stopped during its own BREAK
                    st, said = during(call)
                    assert st == 409 and "stopped" in said, (st, said)
                    assert len(audited()) == n + 2 and "SysRq b" in audited()[-1], audited()[n:]
                    time.sleep(0.2)
                    assert heard() == b"", "the key of a stopped SysRq went out"
                    # longer than the call waits: it goes on
                    st, said = during(call, stop=False)
                    assert (st == 204 and "not finished yet" in said) if call is web else \
                        (st == 202 and '"running"' in said), (st, said)
                    assert _wait(lambda: not running_jobs()), running_jobs()
                    got = bytearray()
                    assert _wait(lambda: got.extend(heard()) or got), \
                        (ann.get("/api/console/jobs?mapping=open00000001")[2][:1500], srv.output()[-1500:])
                    assert got == b"b", got
                    assert len(audited()) == n + 3, audited()[n:]
        finally:
            os.close(slave)
            os.close(master)
    print("SysRq stopped, or longer than the call waits: what is said and audited  OK")


def main():
    test_length()
    test_console_break()
    test_repeat_and_sysrq()
    test_sysrq_ended()
    print("\nPASS: the web console's serial BREAK")


if __name__ == "__main__":
    main()
