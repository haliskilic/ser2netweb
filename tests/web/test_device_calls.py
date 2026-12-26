"""An assistant token acts through the REST API (web/routes/device.py): what the desk (desk.py) says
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
  * a job ends when its token is paused, loses the right or is revoked;
  * a call under way (an exchange, DTR / RTS with what the device says after, BREAK, SysRq, a
    run or CAN frames waited for) ends at once when a person types, takes the line over or
    keeps assistants off it, when they are all paused, and when its token is paused, revoked,
    edited or its time is over: why is told, whether something went out, and nothing the
    device says; the port is let go in a defined state and the person's first key arrives;
  * a call that only reads ends with its token, not with a person; so does a download;
  * a line whose port was changed is another line: the yes for the old one counts no more.

Run: python3 tests/web/test_device_calls.py
"""
import asyncio
import contextlib
import json
import os
import re
import sys
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests._device import FakeDevice
from tests._server import free_port

from ser2netweb import desk, aitokens
from ser2netweb.desk import DETAIL_MAX
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.sequences import exchange
from ser2netweb.sequences.model import parse_item, resolve_params
from ser2netweb.web.auth import hash_token, issue_session
from ser2netweb.web.routes import can, device, history

MINE, OTHER, BUS, BUS2 = "aa11", "bb22", "cc33", "dd44"
M, C = f"/api/v1/mappings/{MINE}", f"/api/v1/can/buses/{BUS}"
FREE = {r: "free" for r in aitokens.RIGHTS}
READ = {"read": "free"}
ASK = {**{r: "ask" for r in aitokens.ACTING}, "read": "free"}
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
    "assistant_tokens": [token(1, "free", FREE), token(2, "ask", ASK, user="op", source="local"),
                      token(3, "look", {"read": "free"}), token(4, "run", {**READ, "run": "free"},
                                                                user="op", source="local"),
                      token(5, "second", FREE),
                      token(6, "work", {**FREE, "control": "ask", "restart": "ask"})]}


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

    def cookie(self, user: str) -> str:
        version = next(u.pwd_version for u in self.state.config.users if u.username == user)
        return "ser2net_session=" + issue_session(self.state.config.secret_key, 600, user, version)

    async def page(self, user: str, path: str) -> tuple[int, str]:
        st, _h, text = await self.app._call(
            "GET", path, None, {"Cookie": self.cookie(user), "Accept-Language": "en"},
            "127.0.0.1", "127.0.0.1:8080")
        return st, text

    async def change(self, name: str, **changes) -> None:
        """Edits the token `name` (no changes: revokes it)."""
        async with self.state.edit_config():
            cfg = self.state.config
            cfg.assistant_tokens = [aitokens.replaced(t, **changes) if t.name == name else t
                                 for t in cfg.assistant_tokens if changes or t.name != name]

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

    def under_way(self, line: str) -> bool:
        return line in self.desk._lines and bool(self.desk._lines[line].calls)

    def fresh(self) -> None:
        """Nobody is at a line any more."""
        for line in list(self.desk._lines):
            self.desk._end_line(line, "test", "test")
        self.desk._acted.clear()
        self.desk._noes.clear()
        for runner in (self.state.supervisor.get_runner(m) for m in (MINE, OTHER)):
            if runner is not None:
                runner.inputs.clear()
        self.desk.unfinished._lines.clear()
        self.mine.heard.clear()


async def test_free(lab: Lab) -> None:
    lab.mine.echo = True
    ask = {"text": "id", "until": {"delimiter": "\\r"}}
    st, got, _h = await lab.call("free", "POST", M + "/exchange", ask)
    assert st == 200 and got["reply"]["text"] == "id\r", (st, got)
    # the line is its own for a moment: another token has to wait, and is told for whom
    st, got, h = await lab.call("second", "POST", M + "/exchange", ask)
    assert st == 409 and got["error"] == "reserved", (st, got)
    assert got["holder"] == "assistant-token:free" and 0 < got["retry_s"] <= 60, got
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
    st, got, _h = await first
    assert st == 409 and got["error"] == "taken_over" and got["sent"] is True, (st, got)
    st, got, _h = await second
    assert st == 409 and got["error"] == "taken_over" and "nothing was sent" in got["detail"], got
    assert "sent" not in got, got
    assert not lab.mine.heard, lab.mine.heard
    # another client writes meanwhile: nothing goes out in between
    runner = lab.state.supervisor.get_runner(MINE)
    for path, body in ((M + "/exchange", {"text": "two"}), (M + "/break", None),
                       (M + "/lines", {"dtr": False})):
        lab.fresh()
        lock = asyncio.Lock() if path.endswith("exchange") else runner._break_lock
        with mock.patch.dict(exchange._turns, {runner: lock}):
            async with lock:
                call = asyncio.ensure_future(lab.call("free", "POST", path, body))
                await asyncio.sleep(0.15)
                assert not call.done(), call.result()
                runner.inputs["client 10.0.0.5:4"] = time.monotonic()
            st, got, _h = await asyncio.wait_for(call, 5)
        assert (st, got["error"]) == (409, "in_use") and "sent" not in got, (path, st, got)
        ser = runner.serial_instance
        assert not lab.mine.heard and ser.dtr and not ser.break_condition, path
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
    assert want.line_name == "Board" and want.label == "op (assistant-token:ask)", want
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
        assert (st, got["error"]) == (400, "too_long") and not lab.desk.waiting(), got
        assert "too long" in got["detail"] and "retry_s" not in got, got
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
        # it resets the device: a token that asks before a reset is asked about too, one that has
        # the right, or has only "run", is not
        for steps in ([{"type": "line", "action": "reset"}], [{"type": "send", "key": "break"}]):
            long["steps"] = [{"type": "send", "text": "one"}, *steps]
            for who in ("free", "run"):
                lab.fresh()
                st, got, _h = await lab.call(who, "POST", "/api/v1/console/run", post)
                assert st in (200, 202) and not lab.desk.waiting(), (who, st, got)
                await lab.state.sequences.wait(lab.state.sequences.get(got["job"]["id"]), 10)
            lab.fresh()
            lab.mine.heard.clear()
            call = asyncio.ensure_future(lab.call("work", "POST", "/api/v1/console/run", post))
            (want,) = await lab.asked(call)
            st, page = await lab.page("eve", "/api/assistants/panel")
            assert "wants to switch control lines of" in page and "also runs something saved" in page
            card = page.split(f'id="ask-{want.id}"')[1].split("</article>")[0]
            assert "is asked again" not in card, "(it may run what is saved unasked)"
            assert (want.right, want.action.kinds) == ("control", ("run", "control")), want
            assert not lab.mine.heard
            lab.desk.answer(want.id, "no", "eve")
            assert (await call)[0] == 403 and not lab.mine.heard, call.result()
        long["steps"] = [{"type": "send", "text": "one"}]
        lab.fresh()
        st, got, _h = await lab.call("work", "POST", "/api/v1/console/run", post)
        assert st in (200, 202) and not lab.desk.waiting(), (st, got)
        await lab.state.sequences.wait(lab.state.sequences.get(got["job"]["id"]), 10)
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
        # a long one: its beginning, as the approval shows it, whatever it is called
        long.update(name="Lo\u202eng", description="for\u2066 all", params=[], steps=[
            {"type": "send", "text": f"{n}\u202e " + "x" * 90} for n in range(500)])
        st, page = await lab.page("eve", f"/assistants/saved/{long['id']}")
        assert st == 200 and "1. send &#34;0\\u202e xxx" in page, page[:3000]
        assert "\n… and " in page and " more steps</div>" in page and "500. send" not in page
        assert "Lo\\u202eng" in page and "for\\u2066 all" in page, page[:3000]
        assert "\u202e" not in page and "\u2066" not in page
        size = len(page)
        long["steps"] = [{"type": "send", "text": "\u202e" * 4000}] * 400   # (megabytes, marked)
        st, page = await lab.page("eve", f"/assistants/saved/{long['id']}")
        assert st == 200 and len(page) < size + 5000, len(page)
        # ... and one whose parameters alone are too long
        long.update(steps=[{"type": "delay", "seconds": 1}], params=[
            {"name": f"p{n}", "default": "\u202e" * 256} for n in range(32)])
        st, page = await lab.page("eve", f"/assistants/saved/{long['id']}")
        assert st == 200 and len(page) < size + 5000 and "\u202e" not in page, len(page)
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
    end = time.monotonic() + 5
    while lab.state.sequences.running_on(MINE):   # (until then nobody else may do anything there)
        assert time.monotonic() < end
        await asyncio.sleep(0.01)
    print("runs: saved items on its own line, its own jobs only  OK")


async def test_flood(lab: Lab) -> None:
    """A token that runs something again and again doesn't fill the audit log: 60 records in a
    minute, then one with how often. The runs go on."""
    lab.fresh()
    state, records = lab.state, lab.state.token_records
    records.flush()
    quick = {"id": "e1" * 8, "name": "One", "eol": "none", "params": [{"name": "a"}],
             "steps": [{"type": "delay", "seconds": 0.001}]}
    state.config.console_library["shared"].append(quick)

    def audited():
        return [r for r in reversed(state.read_audit()) if r["user"].endswith("assistant-token:run)")
                or r["user"] == "assistant-token:run"]
    before, runs = len(audited()), 50
    try:
        for n in range(runs):
            st, got, _h = await lab.call("run", "POST", "/api/v1/console/run", {
                "item": quick["id"], "mapping": MINE, "params": {"a": f"{n} " + "y" * 200}})
            assert st == 202, (n, st, got)
            job = state.sequences.get(got["job"]["id"])
            while job.running:
                await asyncio.sleep(0.001)
        for _n in range(10):   # (refused: not its line)
            assert (await lab.call("run", "POST", f"/api/v1/mappings/{OTHER}/exchange",
                                   {"text": "x"}))[0] in (403, 404)
        mine = audited()[before:]
        assert len(mine) == 60, len(mine)
        state.audit("10.0.0.1", "mapping_update", "x", user="ali")   # (a person's: as ever)
        assert state.read_audit()[0]["user"] == "ali"
        records.flush()
        last = audited()[-1]
        assert last["action"] == "assistant_actions" and len(audited()) == before + 61, last
        name = state.config.get_mapping(MINE).name
        assert f"not recorded one by one: {name}: " in last["detail"], last
        # nothing is lost: each run has its start, its end and what the desk notes
        counted = sum(int(n) for n in re.findall(r"(\d+) api_console_run_end", last["detail"]))
        assert counted + sum(r["action"] == "api_console_run_end" for r in mine) == runs, last
    finally:
        state.config.console_library["shared"].remove(quick)
    print("a flood of runs: 60 audit records in the minute, the rest in one  OK")


async def test_jobs_end(lab: Lab) -> None:
    """A repeated command and BREAK end with what let them."""
    async def change(**changes):
        await lab.change("free", **changes)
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
            await change()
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


async def test_cut(lab: Lab) -> None:
    """Every kind of call × every way the line or the token is taken from it."""
    lab.mine.echo = False
    line, desk = f"m-{MINE}", lab.desk
    ser = lab.state.supervisor.get_runner(MINE).serial_instance

    async def person():   # (a real console; it checks that the first key arrives)
        await lab.app.console(MINE, lab.cookie("op"), lab.mine, b"w")

    async def undo_token():
        await lab.change("free", paused=False, rights=dict(FREE), act_until=0.0)
    ways = (("taken_over", person, None),
            ("kept_off", lambda: desk.keep_off(line, 1, "op"), lambda: desk.let_on(line, "op")),
            ("paused", lambda: desk.pause("op"), lambda: desk.resume("op")),
            ("paused", lambda: lab.change("free", paused=True), undo_token),
            ("no_right", lambda: lab.change("free", rights={"read": "free"}), undo_token),
            ("act_ended", lambda: lab.change("free", act_until=time.time() - 1), undo_token))

    async def said():
        while b"q" not in lab.mine.heard:
            await asyncio.sleep(0.01)
        await lab.answers(b"DEV1 ")
    slow = "dtr off, 8000 ms, dtr on"

    async def switched():
        while ser.dtr:
            await asyncio.sleep(0.01)

    async def breaking():
        while not ser.break_condition:
            await asyncio.sleep(0.01)

    async def captured():
        while not lab.under_way(line):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        await lab.answers(b"DEV1 ")
    calls = ((M + "/exchange", {"text": "q", "timeout_s": 60, "until": {"length": 500}}, said),
             (M + "/lines", {"action": "reset", "capture_s": 30}, captured),
             (M + "/lines", {"steps": slow}, switched),
             (M + "/break", {"ms": 3000}, breaking),
             (M + "/break", {"sysrq": "h", "ms": 3000}, breaking),
             ("/api/v1/console/run?wait=30", {"item": WHO, "mapping": MINE},
              lambda: lab.heard(b"whoami -a\r")))

    async def cut(path, body, begun, code, end, undo):
        lab.fresh()
        call = asyncio.ensure_future(lab.call("free", "POST", path, body))
        start = asyncio.ensure_future(begun())
        await asyncio.wait({start, call}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert start.done() and not call.done(), (path, body, call.done() and call.result())
        await asyncio.sleep(0.05)
        assert not call.done(), (path, call.result())
        at = time.monotonic()
        did = asyncio.ensure_future(end())
        st, got, h = await asyncio.wait_for(call, 5)
        took = time.monotonic() - at
        await did
        await lab.answers(b"DEV2")
        await asyncio.sleep(0.02)
        if undo is not None:
            await undo()
        where = (path, body, code, st, got)
        assert took < 1.5 and got["error"] == code and st == device.STATUS[code], (took, where)
        assert got["sent"] is True and "went out" in got["detail"], where
        assert "DEV" not in json.dumps(got), where
        # (what was sent is not to be sent again after a while: no time for that either)
        assert set(got) <= {"error", "detail", "sent", "holder", "job"} and not header(h, "retry-after"), where
        assert ser.dtr and not ser.break_condition, where
        assert not lab.under_way(line), where
        if "job" in got:
            job = lab.state.sequences.get(got["job"])   # (None: written to the disk by now)
            assert job is None or not job.running, where
    for code, end, undo in ways:
        for path, body, begun in calls:
            await cut(path, body, begun, code, end, undo)
    # revoked: last, as it doesn't come back by itself
    tokens = list(lab.state.config.assistant_tokens)

    async def back():
        async with lab.state.edit_config():
            lab.state.config.assistant_tokens = list(tokens)
    for path, body, begun in calls:
        await cut(path, body, begun, "revoked", lambda: lab.change("free"), back)
    # the port was changed under it, and while a person was asked about it
    m = lab.state.config.get_mapping(MINE)

    async def move(port="dev-new"):
        async with lab.state.edit_config():
            m.serial.port = port

    async def home():
        await move("dev-mine")
    for path, body, begun in calls[:2]:
        await cut(path, body, begun, "changed", move, home)
    lab.fresh()
    call = asyncio.ensure_future(lab.call("ask", "POST", M + "/exchange", {"text": "q"}))
    (want,) = await lab.asked(call)
    await move()
    st, got, _h = await call
    assert (st, got["error"]) == (409, "changed") and not lab.mine.heard, (st, got)
    assert desk.answer(want.id, "15min", "eve") == "gone" and not desk.waiting()
    await home()
    # the server stops: whoever waits is told
    lab.fresh()
    call = asyncio.ensure_future(lab.call("free", "POST", *calls[0][:2]))
    await said()
    desk.close()
    st, got, _h = await asyncio.wait_for(call, 2)
    desk.open()
    assert got["error"] == "paused" and "stopping" in got["detail"] and got["sent"], (st, got)
    lab.fresh()
    print("a call under way: each way it ends, at once, the port let go as it should be, "
          "nothing told of what the device says; the person's first key arrives  OK")


async def test_long_exchange(lab: Lab) -> None:
    """What takes long on the line can be stopped in the middle, and the next call is told what
    stands at the prompt then."""
    lab.fresh()
    lab.mine.echo = False
    line, runner = f"m-{MINE}", lab.state.supervisor.get_runner(MINE)
    ser, writes, real = runner.serial_instance, [], runner.serial_write
    was = ser.baudrate

    async def write(data, *args, **kw):
        writes.append(len(data))
        return await real(data, *args, **kw)
    ask = {"text": "z" * 2000, "until": {"gap_ms": 50}, "timeout_s": 0.3}
    with mock.patch.object(runner, "serial_write", write):
        ser.baudrate = 9600
        call = asyncio.ensure_future(lab.call("free", "POST", M + "/exchange", ask))
        while len(lab.mine.heard) < 300:
            assert not call.done(), call.result()
            await asyncio.sleep(0.01)
        lab.desk.person_acted(line, "op", "typed")
        st, got, _h = await asyncio.wait_for(call, 1)
        await asyncio.sleep(0.4)
        n = len(lab.mine.heard)
        assert (st, got["error"], got["sent"], got["sent_bytes"]) == (409, "taken_over", True, n), (
            got, n)
        assert 300 < n < 1200 and max(writes) == 192, (n, writes)
        assert lab.desk.activity[-1].what.endswith(f": {n} of 2001 bytes went out"), \
            lab.desk.activity[-1]
        # the next one there: refused once, over each way to send something
        half = lab.desk.unfinished._lines[line]
        for name, path, body in ((n, *x) for n in ("free", "ask") for x in (
                (M + "/exchange", {"text": "x"}),
                ("/api/v1/console/run", {"item": WHO, "mapping": MINE}))):
            lab.fresh()
            lab.desk.unfinished._lines[line] = half
            st, got, _h = await asyncio.wait_for(lab.call(name, "POST", path, body), 5)
            assert (st, got["error"]) == (409, "unfinished") and "sent" not in got, (path, st, got)
            assert f"{n} bytes of a command" in got["detail"] and "ctrl-u" in got["detail"], got
            assert not lab.mine.heard and line not in lab.desk.unfinished._lines
            assert not lab.desk.waiting(), "a person was asked about it"
        # ... after bytes (hex, base64) it is a device with frames that is meant, not a prompt
        for given, frame in (("hex", "02 0d " + "41 " * 1998), ("base64", "Ag1B" + "QUFB" * 665)):
            lab.fresh()
            call = asyncio.ensure_future(lab.call("free", "POST", M + "/exchange", {
                "until": {"gap_ms": 50}, "timeout_s": 0.3, given: frame}))
            while len(lab.mine.heard) < 300:
                assert not call.done(), call.result()
                await asyncio.sleep(0.01)
            lab.desk.person_acted(line, "op", "typed")
            st, got, _h = await asyncio.wait_for(call, 1)
            n = got["sent_bytes"]
            frame_half = lab.desk.unfinished._lines[line]
            lab.fresh()
            lab.desk.unfinished._lines[line] = frame_half
            st, got, _h = await lab.call("free", "POST", M + "/exchange", {"hex": "03 06"})
            assert (st, got["error"]) == (409, "unfinished") and f"after {n} bytes (02 0d 41 " in \
                got["detail"] and "own timeout" in got["detail"], (given, st, got)
            assert "ctrl-" not in got["detail"] and not lab.mine.heard, got
        # ... but not one that clears it, nor another kind of token, whose bytes also go in whole
        for name, text in (("free", "\x15help"), ("ci", "z" * 2000)):
            lab.fresh()
            lab.desk.unfinished._lines[line] = half
            writes.clear()
            st, got, _h = await lab.call(name, "POST", M + "/exchange", {**ask, "text": text})
            assert (st, got["error"]) == (504, "no_reply") and writes == [len(text) + 1], (
                name, st, got, writes)
        # more than one call sends
        ser.baudrate = 110
        st, got, _h = await lab.call("free", "POST", M + "/exchange", ask)
        assert st == 400 and "send them in parts" in got["detail"], (st, got)
        assert (await lab.call("ci", "POST", M + "/exchange", ask))[0] == 504
        ser.baudrate = was
    lab.fresh()
    print("a long exchange: stopped in the middle, how much went out, the prompt cleared  OK")


async def test_cut_can(lab: Lab) -> None:
    """Frames that wait in the queue never go once the bus is taken, also after the answer."""
    line, hub = f"c-{BUS}", lab.state.can.hub(BUS)
    frames = {"frames": [{"id": "1", "data": ""}, {"id": "2", "data": ""}]}
    for query in ("?wait=30", "?wait=0"):
        lab.fresh()
        hub.sched.pause("test", 30)   # (they stay queued)
        try:
            call = asyncio.ensure_future(lab.call("free", "POST", f"{C}/send{query}", frames))
            end = time.monotonic() + 5
            while not lab.under_way(line):
                assert time.monotonic() < end and (query == "?wait=0" or not call.done())
                await asyncio.sleep(0.01)
            if query == "?wait=0":
                st, got, _h = await call
                assert st == 200 and not got["done"], (st, got)
                batch = can.batches_of(lab.state).get(BUS, got["batch"])
            lab.desk.person_acted(line, "op", "sent a frame")
            await lab.desk.settled(line)
            if query == "?wait=30":
                st, got, _h = await asyncio.wait_for(call, 2)
                assert st == 409 and got["error"] == "taken_over" and got["sent"] is False, got
                assert [(r["result"], r["error"]) for r in got["results"]] == [
                    ("failed", "cancelled")] * 2, got
            else:
                await asyncio.sleep(0.1)
                assert batch.sink.complete and batch.told()[1] is False, batch.told()
        finally:
            hub.sched.resume("test")
        assert lab.desk.activity[-1].what.endswith(": nothing went out (cancelled)"), \
            lab.desk.activity[-1]
    print("CAN frames still queued: dropped when a person takes the bus  OK")


async def test_reading_ends(lab: Lab) -> None:
    lab.fresh()
    st, got, _h = await lab.call("run", "POST", "/api/v1/console/run",
                                 {"item": WHO, "mapping": MINE})
    assert st == 202, (st, got)
    path = f"/api/v1/console/jobs/{got['job']['id']}?wait=30"
    look = asyncio.ensure_future(lab.call("run", "GET", path))
    await asyncio.sleep(0.1)
    assert not look.done()
    # (the pause stops the job too: its end may be there before the call is told of the pause)
    with mock.patch.object(lab.desk, "_end_reading", lambda: None), \
            mock.patch.object(desk, "CALL_LOOK_S", 30.0):
        await lab.change("run", paused=True)
        st, got, _h = await asyncio.wait_for(look, 5)
    assert (st, got.get("error")) == (403, "paused") and set(got) == {"error", "detail"}, (st, got)
    await lab.change("run", paused=False)
    st, got, _h = await lab.call("run", "POST", "/api/v1/console/run",
                                 {"item": WHO, "mapping": MINE})
    assert st == 202, (st, got)
    path = f"/api/v1/console/jobs/{got['job']['id']}?wait=30"
    with mock.patch.object(lab.desk, "_end_token"):   # (the job goes on: only the wait ends)
        look = asyncio.ensure_future(lab.call("run", "GET", path))
        await asyncio.sleep(0.1)
        await lab.change("run", rights={"read": "free"})
        st, got, _h = await asyncio.wait_for(look, 2)
    assert (st, got["error"]) == (403, "no_right"), (st, got)
    await lab.change("run", rights={"run": "free"})
    # the history: a long read, and the pieces of a download
    calls = history.calls_of(lab.state)
    gate, at_it = asyncio.Event(), asyncio.Event()

    async def slow(request, who):
        at_it.set()
        await gate.wait()
        return history.JSONResponse({"secret": 1})
    endpoint = history._api_endpoint(lab.state, slow, "viewer")
    tok = next(t for t in lab.state.config.assistant_tokens if t.name == "look")
    request = SimpleNamespace(state=SimpleNamespace(device_reach=aitokens.Reach(
        f"m-{MINE}", aitokens.READ)))
    with mock.patch.object(aitokens, "of_request", return_value=tok), \
            mock.patch.object(history, "who_of_token",
                              return_value=SimpleNamespace(rank=3, scope="")):
        call = asyncio.ensure_future(endpoint(request))
        await asyncio.wait_for(at_it.wait(), 5)
        lab.desk.person_acted(f"m-{MINE}", "op", "typed")
        await asyncio.sleep(0.05)
        assert not call.done(), "a person ends no reading"
        over = device.over(request, lab.state)
        assert over() is None
        await lab.change("look", paused=True)
        answer = await asyncio.wait_for(call, 2)
        assert answer.status_code == 403 and b"secret" not in answer.body, answer.body
        assert over().code == "paused"
        await lab.change("look", paused=False)

        # a download is broken off, and its place given back
        pieces, left, ended = iter((b"one", b"two", b"three")), [], []
        down = history._Download(
            history._Pull(pieces, pool=calls.work.pools["download"]), calls.work,
            lambda: ended.append(1), device.over(request, lab.state))

        async def send(msg):
            if msg.get("body"):
                left.append(msg["body"])
                await lab.change("look", paused=True)
        with contextlib.suppress(Exception):
            await down({"type": "http", "asgi": {"spec_version": "2.4"}},
                       asyncio.Event().wait, send)
        await lab.change("look", paused=False)
        assert left == [b"one"] and ended == [1], (left, ended)
    lab.fresh()
    print("a call that only reads ends with its token, not with a person  OK")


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
            await test_flood(lab)
            await test_cut(lab)
            await test_long_exchange(lab)
            await test_cut_can(lab)
            await test_reading_ends(lab)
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
        cfg = app.state.config
        assert len(cfg.assistant_tokens) == len(CONFIG["assistant_tokens"]), cfg.load_notes
        app.loop.run_until_complete(scenario(app))
    print("PASS: the REST calls that act on a line, with an assistant token")


if __name__ == "__main__":
    main()
