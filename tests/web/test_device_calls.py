"""A device token acts through the REST API (web/routes/device.py): what the desk (desk.py) says
goes before anything reaches the device.

Two stand-in boards (TCP servers in place of the serial ports) and a simulated CAN bus; every
token reaches the first board and the bus. The second board never gets a byte.

  * free rights: exchange, DTR / RTS, BREAK (also repeated and with a SysRq key: jobs), restart,
    CAN frames (a queued one waits 10 s at the longest) and the saved commands and sequences;
    a mapping or bus a person stopped isn't started by a restart;
  * the refusals: another token at work (its name, Retry-After), a person at the line, a right
    it doesn't have; a line taken while the call waited for the port: nothing goes out;
  * "ask": the call waits and nothing is sent before the yes; a no, no answer in time (the
    same call again goes on waiting), a client that hangs up meanwhile;
  * runs: library items only, on one line of its own, not another line's or account's items;
    it sees and stops the jobs it started and no other;
  * a job ends when its token is paused, loses the right or is revoked.

Run: python3 tests/web/test_device_calls.py
"""
import asyncio
import contextlib
import json
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests._device import FakeDevice
from tests._server import free_port

from ser2netweb import devtokens
from ser2netweb.desk import DETAIL_MAX
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.sequences.model import parse_item, resolve_params
from ser2netweb.web.auth import hash_token, issue_session
from ser2netweb.web.routes import can, device

MINE, OTHER, BUS, BUS2 = "aa11", "bb22", "cc33", "dd44"
M, C = f"/api/v1/mappings/{MINE}", f"/api/v1/can/buses/{BUS}"
FREE = {r: "free" for r in devtokens.RIGHTS}
READ = {"read": "free"}
ASK = {**{r: "ask" for r in devtokens.ACTING}, "read": "free"}
OPERATOR = "operator-token-" + "x" * 20
WHO, VER, TICK, THEIRS, OPS, EVES = (f"{n:016x}" for n in range(0xa0, 0xa6))   # library items


def raw_token(name: str) -> str:
    return f"s2n_{name}-" + "y" * 30


def token(n: int, name: str, rights, lines=(f"m-{MINE}", f"c-{BUS}"), **extra) -> dict:
    return {"id": f"{n:016x}", "name": name, "sha256": hash_token(raw_token(name)),
            "created": time.time(), "lines": list(lines), "rights": dict(rights), **extra}


def mapping(mid: str, name: str, port: str) -> dict:
    return {"id": mid, "name": name, "enabled": True, "kind": "net", "serial": {"port": port},
            "options": {"line_actions": [{"name": "reset", "steps": "rts on, 20 ms, rts off"}]},
            "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()}}


def bus(bid: str, name: str) -> dict:
    return {"id": bid, "name": name, "enabled": True, "tx": {"enabled": True},
            "bus": {"bitrate": 500000, "listen_only": False},
            "adapter": {"backend": "sim", "channel": "devicecalls"}}


CONFIG = {
    "users": [{"username": "op", "password_hash": "x", "role": "operator"},
              {"username": "eve", "password_hash": "x", "role": "operator"}],
    "api_tokens": [{"id": "ab" * 8, "name": "ci", "sha256": hash_token(OPERATOR),
                    "role": "operator", "created": time.time(), "expires": 0}],
    "mappings": [mapping(MINE, "Board", "dev-mine"), mapping(OTHER, "Neighbour", "dev-other")],
    "can_buses": [bus(BUS, "Bench"), bus(BUS2, "Rack")],
    "console_library": {
        "shared": [{"id": WHO, "name": "Who", "steps": [
            {"type": "send", "text": "whoami {arg}"}, {"type": "wait", "text": "root"}],
            "params": [{"name": "arg", "default": "-a"}]},
            {"id": VER, "name": "Version", "kind": "command", "text": "ver"},
            {"id": TICK, "name": "Tick", "kind": "command", "text": "t", "repeat_s": 1}],
        "mappings": {OTHER: [{"id": THEIRS, "name": "Neighbour's", "kind": "command",
                              "text": "x"}]},
        "users": {"op": [{"id": OPS, "name": "Op's own", "kind": "command",
                             "text": "secret-word"}],
                     "eve": [{"id": EVES, "name": "Eve's own", "kind": "command",
                              "text": "x"}]}},
    "device_tokens": [token(1, "free", FREE), token(2, "ask", ASK, user="op", source="local"),
                      token(3, "look", {"read": "free"}), token(4, "run", {**READ, "run": "free"},
                                                                user="op", source="local"),
                      token(5, "second", FREE)]}


class Lab:
    def __init__(self, app: App) -> None:
        self.app, self.state, self.desk = app, app.state, app.state.desk
        self.mine, self.other = FakeDevice(), FakeDevice()

    async def open(self, settings):
        return await (self.mine if settings.port == "dev-mine" else self.other).open(settings)

    async def call(self, name, method, path, body=None, hang_up=None):
        """(status, answer, headers). `hang_up`: an event after which the client is gone."""
        headers = {"Authorization": f"Bearer {OPERATOR if name == 'ci' else raw_token(name)}"}
        if hang_up is None:
            st, h, text = await self.app._call(method, path, None, headers, "127.0.0.1",
                                               "127.0.0.1:8080", body)
            return st, json.loads(text) if text.startswith("{") else text, h
        raw, first, out = json.dumps(body).encode(), [True], []

        async def receive():
            if first:
                first.clear()
                return {"type": "http.request", "body": raw, "more_body": False}
            await hang_up.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            out.append(msg)
        await self.app.app({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
            "root_path": "", "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 8080),
            "headers": [(b"host", b"127.0.0.1:8080"), (b"content-type", b"application/json"),
                        (b"authorization", headers["Authorization"].encode()),
                        (b"content-length", str(len(raw)).encode())]}, receive, send)
        return out[0]["status"], "", []

    async def page(self, user: str, path: str) -> tuple[int, str]:
        version = next(u.pwd_version for u in self.state.config.users if u.username == user)
        session = issue_session(self.state.config.secret_key, 600, user, version)
        st, _h, text = await self.app._call(
            "GET", path, None, {"Cookie": f"ser2net_session={session}", "Accept-Language": "en"},
            "127.0.0.1", "127.0.0.1:8080")
        return st, text

    async def answers(self, text: bytes) -> None:
        for end in self.mine._ends:
            end.write(text)

    async def heard(self, what: bytes, timeout: float = 5) -> None:
        end = time.monotonic() + timeout
        while what not in self.mine.heard:
            assert time.monotonic() < end, (what, bytes(self.mine.heard))
            await asyncio.sleep(0.01)
        self.mine.heard.clear()

    async def asked(self, call):
        """The request waiting for a person, once `call` made it."""
        end = time.monotonic() + 5
        while len(self.desk.waiting()) != 1:
            assert not call.done(), call.result()
            assert time.monotonic() < end, self.desk.waiting()
            await asyncio.sleep(0.01)
        return self.desk.waiting()

    def fresh(self) -> None:
        """Nobody is at a line any more."""
        for line in list(self.desk._lines):
            self.desk._end_line(line, "test", "test")
        self.desk._acted.clear()
        for runner in (self.state.supervisor.get_runner(m) for m in (MINE, OTHER)):
            if runner is not None:
                runner.inputs.clear()
        self.mine.heard.clear()


async def test_free(lab: Lab) -> None:
    lab.mine.echo = True
    ask = {"text": "id", "until": {"delimiter": "\\r"}}
    st, got, _h = await lab.call("free", "POST", M + "/exchange", ask)
    assert st == 200 and got["reply"]["text"] == "id\r", (st, got)
    # the line is its own for a moment: another token has to wait, and is told for whom
    st, got, h = await lab.call("second", "POST", M + "/exchange", ask)
    assert st == 409 and got["error"] == "reserved", (st, got)
    assert got["holder"] == "device-token:free" and 0 < got["retry_s"] <= 60, got
    assert int(header(h, "retry-after")) >= got["retry_s"], h
    # (what it does itself is no other client's writing)
    assert (await lab.call("free", "POST", M + "/exchange", ask))[0] == 200
    st, got, _h = await lab.call("look", "POST", M + "/exchange", ask)
    assert st == 403 and got["error"] == "forbidden", (st, got)

    for body in ({"action": "reset"}, {"pulse": "dtr", "ms": 10}, {"rts": False, "capture_s": 0.1}):
        st, got, _h = await lab.call("free", "POST", M + "/lines", body)
        assert st == 200, (body, st, got)
    assert (await lab.call("free", "POST", M + "/lines", {"action": "nosuch"}))[0] == 404
    assert (await lab.call("free", "POST", M + "/lines", {"steps": "xx"}))[0] == 400
    st, got, _h = await lab.call("free", "POST", M + "/break")
    assert (st, got.get("sent")) == (200, True), (st, got)
    st, got, _h = await lab.call("free", "POST", M + "/break", {"sysrq": "h"})
    assert st == 200 and lab.desk.owns_job(f"{1:016x}", got["job"]["id"], "serial"), (st, got)
    acts = [a.what for a in lab.desk.activity if a.result == "done"]
    for what in ("send 3 bytes and read the answer", "switch DTR / RTS: reset",
                 "switch DTR / RTS: pulse dtr 10 ms", "and the SysRq key “h”"):
        assert any(what in a for a in acts), (what, acts)
    lab.mine.echo = False

    # a person comes to the line
    lab.desk.person_acted(f"m-{MINE}", "op", "typed")
    for path, body in (("/exchange", ask), ("/lines", {"action": "reset"}), ("/break", None),
                       ("/restart", None)):
        st, got, h = await lab.call("free", "POST", M + path, body)
        assert st == 409 and got["error"] == "taken_over" and got["holder"] == "op", (path, got)
        assert header(h, "retry-after"), path
    # ... which is nothing to an ordinary token
    assert (await lab.call("ci", "POST", M + "/lines", {"action": "reset"}))[0] == 200
    print("free: exchange, DTR / RTS, BREAK; who has the line comes first  OK")


async def test_taken_while_waiting(lab: Lab) -> None:
    """A person comes while the call waits for its turn at the port."""
    lab.fresh()
    first = asyncio.ensure_future(lab.call("free", "POST", M + "/exchange", {
        "text": "one", "until": {"length": 50}, "timeout_s": 1}))
    await lab.heard(b"one\r")
    second = asyncio.ensure_future(lab.call("free", "POST", M + "/exchange", {
        "text": "two", "timeout_s": 5}))
    await asyncio.sleep(0.2)
    lab.desk.person_acted(f"m-{MINE}", "op", "typed")
    assert (await first)[0] == 504
    st, got, _h = await second
    assert st == 409 and got["error"] == "taken_over" and "nothing was sent" in got["detail"], got
    assert not lab.mine.heard, lab.mine.heard
    print("a line taken while a call waits for the port: nothing goes out  OK")


async def test_restart(lab: Lab) -> None:
    lab.fresh()
    opens = lab.mine.opens
    st, got, _h = await lab.call("free", "POST", M + "/restart")
    assert st == 200 and got["action"] == "restart", (st, got)
    end = time.monotonic() + 5
    while lab.mine.opens == opens and time.monotonic() < end:
        await asyncio.sleep(0.01)
    assert lab.mine.opens > opens
    for path in (M + "/start", M + "/stop", C + "/start", C + "/stop"):
        assert (await lab.call("free", "POST", path))[0] == 403, path
    # one that a person stopped stays stopped
    m = lab.state.config.get_mapping(MINE)
    async with lab.state.edit_config():
        m.enabled = False
    st, got, _h = await lab.call("free", "POST", M + "/restart")
    assert st == 409 and got["error"] == "stopped" and not m.enabled, (st, got)
    async with lab.state.edit_config():
        m.enabled = True
    st, got, _h = await lab.call("free", "POST", C + "/restart")
    assert st == 200, (st, got)
    b = lab.state.config.get_can_bus(BUS)
    async with lab.state.edit_config():
        b.enabled = False
    assert (await lab.call("free", "POST", C + "/restart"))[0] == 409 and not b.enabled
    async with lab.state.edit_config():
        b.enabled = True
    await lab.state.can.apply(list(lab.state.config.can_buses))
    print("restart: a running one; what a person stopped stays stopped  OK")


async def test_can(lab: Lab) -> None:
    lab.fresh()
    asked = []
    hub = lab.state.can.hub(BUS)
    submit = hub.submit
    with mock.patch.object(hub, "submit", side_effect=lambda s, reqs: (
            asked.extend(reqs), submit(s, reqs))[1]):
        st, got, _h = await lab.call("free", "POST", C + "/send?wait=5", {"frames": [
            {"id": "123", "data": "0102", "max_age_ms": 500_000}, {"id": "18DAF110x", "data": ""},
            {"id": "7ff", "rtr": True, "len": 4, "max_age_ms": 20}]})
    assert st == 200 and got["done"] and got["results"][0]["result"] == "sent", (st, got)
    ages = [r.max_age_ns // 1_000_000 for r in asked]
    assert ages[0] == device.CAN_MAX_AGE_MS and 0 < ages[1] <= device.CAN_MAX_AGE_MS \
        and ages[2] == 20, ages
    assert device.can_frames(asked).what == "send 3 CAN frames: 123#0102, 18DAF110#, 7FF#R4"
    batch = f"{C}/send/{got['batch']}"
    assert (await lab.call("free", "GET", batch))[0] == 200
    assert (await lab.call("second", "GET", batch))[0] == 404
    assert (await lab.call("second", "DELETE", batch))[0] == 404
    assert (await lab.call("look", "GET", batch))[0] == 403
    st, got, _h = await lab.call("second", "POST", C + "/send", {"id": "1", "data": ""})
    assert st == 409 and got["error"] == "reserved", (st, got)
    # (frames of which none went out keep nobody off: the line is free at once)
    lab.fresh()
    with mock.patch.object(hub, "tx_refusal", return_value="tx-disabled"):
        st, got, _h = await lab.call("free", "POST", C + "/send", {"id": "1", "data": ""})
    assert st == 200 and got["results"][0]["result"] == "tx-disabled", (st, got)
    assert lab.desk.activity[-1].result == "not_done" and lab.desk.reservation(f"c-{BUS}") is None
    assert lab.desk.activity[-1].what.endswith(": nothing went out (tx-disabled)")
    assert (await lab.call("second", "POST", C + "/send", {"id": "1", "data": ""}))[0] == 200
    # what is written down is what went out, also when that shows after the answer
    lab.fresh()
    some = mock.patch.object(hub, "tx_refusal", side_effect=lambda _s, can_id, *_a: (
        "tx-disabled" if can_id == 2 else ""))
    with some:
        st, got, _h = await lab.call("free", "POST", C + "/send?wait=5", {"frames": [
            {"id": "1", "data": ""}, {"id": "2", "data": ""}]})
    assert st == 200 and got["done"] and lab.desk.activity[-1].what.endswith(
        ": 1 of 2 frames went out (tx-disabled)"), (got, lab.desk.activity[-1])
    lab.fresh()
    before = len(lab.desk.activity)
    with mock.patch.object(hub, "submit"), mock.patch.object(can, "SEND_LINGER_S", 0.1):
        st, got, _h = await lab.call("free", "POST", C + "/send?wait=0",
                                     {"id": "1", "data": "", "max_age_ms": 50})
        assert st == 200 and not got["done"] and len(lab.desk.activity) == before, got
        await asyncio.sleep(0.4)
    assert len(lab.desk.activity) == before + 1 and lab.desk.activity[-1].what.endswith(
        ": 0 of 1 frame went out (session-closed)"), lab.desk.activity[-1]
    assert any("0 of 1 frame went out" in r["detail"] for r in lab.state.read_audit())
    lab.fresh()
    assert (await lab.call("free", "POST", f"/api/v1/can/buses/{BUS2}/send",
                           {"id": "1", "data": ""}))[0] == 403
    print("CAN frames: its own bus, not queued for long, its own batches  OK")


async def test_ask(lab: Lab) -> None:
    lab.fresh()
    lab.mine.echo = True
    ask = {"hex": "72 6d 0d", "until": {"length": 3}}

    def post(**kw):
        return asyncio.ensure_future(lab.call("ask", "POST", M + "/exchange", ask, **kw))
    call = post()
    (want,) = await lab.asked(call)
    assert want.action.data == b"rm\r" and want.action.right == "send", want.action
    assert want.line_name == "Board" and want.label == "op (device-token:ask)", want
    await asyncio.sleep(0.3)
    assert not lab.mine.heard and not call.done()
    assert lab.desk.answer(want.id, "once", "eve") == ""
    st, got, _h = await call
    assert st == 200 and got["reply"]["hex"] == "72 6d 0d", (st, got)
    lab.mine.heard.clear()
    # once is once; a no is a no
    call = post()
    (want,) = await lab.asked(call)
    lab.desk.answer(want.id, "no", "eve")
    st, got, _h = await call
    assert st == 403 and got["error"] == "denied" and got["approval"] == want.id, (st, got)
    st, got, _h = await post()
    assert st == 403 and got["error"] == "denied" and not lab.mine.heard, (st, got)
    # nobody answers in time: the same call again goes on waiting
    lab.fresh()
    with mock.patch.object(device, "ASK_WAIT_S", 0.2):
        st, got, h = await post()
        assert st == 409 and got["error"] == "waiting" and got["left_s"] > 60, (st, got)
        assert header(h, "retry-after") == "1", h
    call = post()
    (want,) = await lab.asked(call)
    assert want.id == got["approval"], (want.id, got)
    lab.desk.answer(want.id, "once", "eve")
    assert (await call)[0] == 200
    lab.mine.heard.clear()
    # a client that hangs up: a yes that comes later sends nothing
    gone = asyncio.Event()
    call = post(hang_up=gone)
    (want,) = await lab.asked(call)
    gone.set()
    assert (await call)[0] == 499
    lab.desk.answer(want.id, "once", "eve")
    await asyncio.sleep(0.3)
    assert not lab.mine.heard, lab.mine.heard
    lab.fresh()
    # the other actions show what they are
    for path, body, what, detail in (
            (M + "/lines", {"action": "reset"}, "switch DTR / RTS: reset", "rts on, 20 ms, rts off"),
            (M + "/break", {"repeat_for_s": 5}, "send a serial BREAK (", ""),
            (M + "/restart", None, "restart the mapping", ""),
            (C + "/restart", None, "restart the CAN bus", ""),
            (C + "/send", {"id": "12", "data": "aa"}, "send 1 CAN frame: 012#AA", "012#AA"),
            ("/api/v1/console/run", {"item": WHO, "mapping": MINE, "params": {"arg": "-b"}},
             "run the saved sequence “Who”", 'arg = "-b"'),
            ("/api/v1/console/run", {"item": OPS, "mapping": MINE},
             "run the saved command “Op's own”",
             'from the personal library of op\n1. send "secret-word" CR')):
        call = asyncio.ensure_future(lab.call("ask", "POST", path, body))
        (want,) = await lab.asked(call)
        assert what in want.action.what and detail in want.action.detail, (path, want.action)
        assert "secret-word" not in want.action.what, "(it is in the audit log)"
        if "“Who”" in what:
            assert "whoami -b" in want.action.detail, want.action
        lab.desk.answer(want.id, "no", "eve")
        assert (await call)[0] == 403, path
        lab.fresh()
    assert not lab.mine.heard
    # what is wrong with a call is said before anybody is asked
    for path, body, status in (
            (M + "/exchange", {"hex": "zz"}, 400), (M + "/break", {"ms": -1}, 400),
            ("/api/v1/console/run", {"item": WHO, "mapping": MINE, "params": {"x": "1"}}, 400),
            (C + "/send", {"id": "zz"}, 400)):
        assert (await lab.call("ask", "POST", path, body))[0] == status, path
    assert not lab.desk.waiting()
    lab.mine.echo = False
    print("ask: nothing before the yes; a no, no answer, a client that is gone  OK")


async def test_saved(lab: Lab) -> None:
    """What is asked about a saved item: all of it as text, the yes is for that very item."""
    cfg, shared = lab.state.config, lab.state.config.console_library["shared"]
    options = cfg.get_mapping(MINE).options

    def run(item, values=None, **more):
        what = parse_item(item)
        return device.SavedRun(lab.state, MINE, item["id"], what,
                               resolve_params(what, values) if values is not None else {}, **more)
    long = {"id": "f0" * 8, "name": "Long", "eol": "lf", "char_delay_ms": 5, "timeout_s": 7,
            "errors": [{"text": "Error\r"}, {"regex": "E\\d+"}],
            "params": [{"name": "host", "default": "a"}], "steps": [
                {"type": "send", "text": "ping {host}\n2. send \"x\" LF", "echo": True},
                {"type": "send", "hex": "0d 0A"}, {"type": "send", "key": "ctrl-c"},
                {"type": "send", "key": "break"}, {"type": "send", "key": "break", "ms": 900},
                {"type": "wait", "text": "{host}"}, {"type": "wait", "regex": "^{host}\\s",
                                                     "timeout_s": 90},
                {"type": "verify", "text": "ok"}, {"type": "delay", "seconds": 1.5},
                {"type": "line", "action": "reset"}, {"type": "line", "set": "dtr on"}]}
    shared.append(long)
    try:
        act = run(long, {"host": 'h." 9. x\u202e'}).action()
        value = r'"h.\" 9. x\u202e"'
        assert act.what == "run the saved sequence “Long”" and act.detail.split("\n") == [
            "from the shared library", f"host = {value}", "pauses: 5 ms after each character",
            r'stops when the device prints "Error\r" or /E\d+/',
            r'1. send "ping h.\" 9. x\u202e" LF "2. send \"x\" LF" LF, '
            "its echo is checked (up to 2 s)",
            "2. send hex 0d 0a", "3. send the key ctrl-c (hex 03)",
            f"4. send a serial BREAK of {options.break_ms} ms",
            "5. send a serial BREAK of 900 ms", f"6. wait up to 7 s for {value}",
            r'7. wait up to 90 s for /^h\."\ 9\.\ x\u202e\s/',
            '8. check that the answer has "ok" (up to 7 s)', "9. pause 1.5 s",
            '10. switch DTR / RTS as "reset": "rts on, 20 ms, rts off"',
            '11. switch DTR / RTS: "dtr on"'], act.detail
        # too long: the first steps and how many more; the yes is for the others too
        long["steps"] = [{"type": "send", "text": f"{n} " + "x" * 90} for n in range(200)]
        act = run(long, {}).action()
        last = act.detail.split("\n")[-1]
        shown = sum(line.split(".")[0].isdigit() for line in act.detail.split("\n"))
        assert len(act.detail) <= DETAIL_MAX and 20 < shown < 200, (len(act.detail), shown)
        assert last == f"… and {200 - shown} more steps", last
        long["steps"][199]["text"] = "rm"
        other = run(long, {}).action()
        assert other.detail == act.detail and other.digest() != act.digest()
        long["steps"] = [{"type": "send", "text": "\u202e" * 4096}, {"type": "delay", "seconds": 1}]
        act = run(long, {}).action()
        assert len(act.detail) <= DETAIL_MAX and act.detail.endswith("\n… and 1 more step"), \
            act.detail[-90:]
        assert "\u202e" not in act.detail and "more characters)" in act.detail
        # a value is never cut: too many of them are no question to a person
        long["params"] = [{"name": f"p{n}", "default": "v" * 200} for n in range(30)]
        assert len(run(long, {}).action().detail) > DETAIL_MAX
        lab.fresh()
        post = {"item": long["id"], "mapping": MINE}
        st, got, _h = await lab.call("ask", "POST", "/api/v1/console/run", post)
        assert st == 429 and "too long" in got["detail"] and not lab.desk.waiting(), got
        # how often and how long a command repeats, as it will
        tick = next(i for i in shared if i["id"] == TICK)
        assert run(tick).action().what.endswith(" every 1 s for 3600 s")
        assert run(tick, repeat_for_s=60, repeat_count=3).action().what.endswith(
            " every 1 s for 60 s, at most 3 times")
        # changed between the question and the yes: nothing is started
        long["params"], long["steps"] = [], [{"type": "send", "text": "one"},
                                             {"type": "line", "action": "reset"}]
        line = options.line_actions[0]
        for change, back in (
                (lambda: long["steps"].append({"type": "send", "text": "two"}),
                 lambda: long["steps"].pop()),
                (lambda: shared.remove(long), lambda: shared.append(long)),
                (lambda: setattr(line, "steps", "dtr on"),
                 lambda: setattr(line, "steps", "rts on, 20 ms, rts off"))):
            lab.fresh()
            lab.mine.heard.clear()
            call = asyncio.ensure_future(lab.call("ask", "POST", "/api/v1/console/run", post))
            (want,) = await lab.asked(call)
            change()
            lab.desk.answer(want.id, "once", "eve")
            st, got, _h = await call
            back()
            assert st == 409 and got["error"] == "changed", (st, got)
            assert not lab.mine.heard, got
        # who is asked finds all of it on a page, where it is theirs to see
        lab.fresh()
        call = asyncio.ensure_future(lab.call("ask", "POST", "/api/v1/console/run",
                                              {"item": OPS, "mapping": MINE}))
        (want,) = await lab.asked(call)
        link = f'href="/assistants/saved/{OPS}?mapping={MINE}"'
        for user, sees in (("op", True), ("eve", False)):
            st, page = await lab.page(user, "/api/assistants/panel")
            assert st == 200 and "send &#34;secret-word&#34; CR" in page, page
            assert (link in page) is sees, (user, page)
            st, page = await lab.page(user, f"/assistants/saved/{OPS}")
            assert st == (200 if sees else 404) and ("secret-word" in page) is sees, (user, st)
        lab.desk.answer(want.id, "no", "eve")
        assert (await call)[0] == 403
        st, page = await lab.page("eve", f"/assistants/saved/{WHO}?mapping={MINE}")
        assert st == 200 and "send &#34;whoami {arg}&#34; CR" in page, page
        assert "arg = &#34;-a&#34; unless given" in page, page
        assert (await lab.page("eve", "/assistants/saved/nosuch"))[0] == 404
    finally:
        if long in shared:
            shared.remove(long)
    lab.fresh()
    print("saved items: asked about as text, within bounds; a changed one doesn't run  OK")


async def test_runs(lab: Lab) -> None:
    lab.fresh()
    run = "/api/v1/console/run"

    async def post(body, name="run", query=""):
        return (await lab.call(name, "POST", run + query, body))[:2]
    call = asyncio.ensure_future(post({"item": WHO, "mapping": MINE}, query="?wait=5"))
    await lab.heard(b"whoami -a\r")
    await lab.answers(b"root\r\n")
    st, got = await call
    assert st == 200 and got["job"]["state"] == "done", (st, got)
    jid = got["job"]["id"]
    st, _got = await post({"item": OPS, "mapping": MINE}, query="?wait=5")
    assert st == 200
    await lab.heard(b"secret-word\r")
    # another line, and one that doesn't exist: the same answer; so for the items
    gone = await post({"item": VER, "mapping": "nosuch"})
    assert gone[0] == 404 and gone == await post({"item": VER, "mapping": OTHER}), gone
    gone = await post({"item": "nosuch", "mapping": MINE})
    assert gone[0] == 404, gone
    for item in (THEIRS, EVES):
        assert await post({"item": item, "mapping": MINE}) == gone, item
    for body in ({"command": {"name": "x", "text": "rm"}, "mapping": MINE},
                 {"sequence": {"name": "x", "steps": [{"type": "send", "text": "rm"}]},
                  "mapping": MINE},
                 {"item": WHO, "targets": [{"mapping": MINE}]},
                 {"item": WHO, "csv": f"mapping\n{OTHER}\n"}):
        st, got = await post(body)
        assert st == 400 and "saved commands" in got["detail"], (body, st, got)
    assert (await post({"item": VER, "mapping": MINE}, "look"))[0] == 403
    # its own jobs, nobody else's
    path = f"/api/v1/console/jobs/{jid}"
    for sub in ("", "/transcript"):
        assert (await lab.call("run", "GET", path + sub))[0] == 200, sub
        missing = await lab.call("run", "GET", "/api/v1/console/jobs/nosuch" + sub)
        assert missing[0] == 404
        assert (await lab.call("free", "GET", path + sub))[:2] == missing[:2], sub
        assert (await lab.call("ci", "GET", path + sub))[0] == 200, sub
    lab.fresh()
    st, got, _h = await lab.call("ci", "POST", run, {"item": TICK, "mapping": MINE})
    assert st == 202
    theirs = f"/api/v1/console/jobs/{got['job']['id']}/stop"
    assert (await lab.call("free", "POST", theirs))[0] == 404
    assert (await lab.call("ci", "POST", theirs))[0] == 200
    print("runs: saved items on its own line, its own jobs only  OK")


async def test_jobs_end(lab: Lab) -> None:
    """A repeated command and BREAK end with what let them."""
    async def change(**changes):
        async with lab.state.edit_config():
            cfg = lab.state.config
            cfg.device_tokens = [devtokens.replaced(t, **changes) if t.name == "free" else t
                                 for t in cfg.device_tokens]

    async def revoke():
        async with lab.state.edit_config():
            lab.state.config.device_tokens = [t for t in lab.state.config.device_tokens
                                              if t.name != "free"]
    for how in ("paused", "rights", "lines", "act_until", "revoked"):
        lab.fresh()
        jobs = []
        for path, body in (("/api/v1/console/run", {"item": TICK, "mapping": MINE}),
                           (M + "/break", {"repeat_for_s": 30})):
            if path.endswith("/break") and how != "paused":
                continue
            st, got, _h = await lab.call("free", "POST", path, body)
            assert st == 202, (how, st, got)
            jobs.append(lab.state.sequences.get(got["job"]["id"]))
        assert all(j.running for j in jobs)
        if how == "paused":
            await change(paused=True)
        elif how == "rights":
            await change(rights={"read": "free"})
        elif how == "lines":
            await change(lines=(f"c-{BUS}",))
        elif how == "act_until":
            await change(act_until=time.time() - 1)
        else:
            await revoke()
        end = time.monotonic() + 5
        while any(j.running for j in jobs):
            assert time.monotonic() < end, (how, [j.status() for j in jobs])
            await asyncio.sleep(0.01)
        st, got, _h = await lab.call("free", "POST", M + "/exchange", {"text": "x"})
        assert st == (401 if how == "revoked" else 403), (how, st, got)
        if how != "revoked":
            await change(paused=False, rights=dict(FREE), act_until=0.0,
                         lines=(f"m-{MINE}", f"c-{BUS}"))
    print("jobs: they end when the token is paused, changed or revoked  OK")


async def scenario(app: App) -> None:
    lab = Lab(app)
    await lab.mine.start()
    await lab.other.start()
    with mock.patch.object(serial_io, "open_serial", lab.open), \
            mock.patch.object(serial_link, "open_serial", lab.open, create=True):
        for m in app.state.config.mappings:
            await app.state.supervisor.apply_mapping(m)
        await app.state.can.apply(list(app.state.config.can_buses))
        end = time.monotonic() + 10
        while not (lab.mine.opens and lab.other.opens):
            assert time.monotonic() < end, "the boards were not opened"
            await asyncio.sleep(0.01)
        try:
            await test_free(lab)
            await test_taken_while_waiting(lab)
            await test_restart(lab)
            await test_can(lab)
            await test_ask(lab)
            await test_saved(lab)
            await test_runs(lab)
            await test_jobs_end(lab)
            assert not lab.other.heard, bytes(lab.other.heard)
        finally:
            lab.desk.close()
            await app.state.supervisor.stop_all()
            await app.state.can.stop_all()
            for dev in (lab.mine, lab.other):
                with contextlib.suppress(Exception):
                    dev.server.close()


def main() -> None:
    with App(CONFIG) as app:
        assert len(app.state.config.device_tokens) == 5, app.state.config.load_notes
        app.loop.run_until_complete(scenario(app))
    print("ALL OK")


if __name__ == "__main__":
    main()
