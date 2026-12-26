"""An AI assistant works on real lines through POST /mcp with a device token
(ser2netweb/web/mcp_act.py, web/mcp_listen.py, and web/mcp.py for device tokens).

In this process, with simulated boards (tests/_uboot_sim.py: U-Boot and the Linux it boots),
scripted devices, a Modbus slave and a simulated CAN bus:
  * the tools a token sees follow its rights and the kinds of its lines; other tokens see
    exactly the five reading tools; another line is answered as one that doesn't exist, and no
    answer names it;
  * arguments: nested schemas, wrong combinations, before anybody is asked;
  * a command and its answer: the echo doesn't count (also broken over lines, cut in pieces, or
    missing), nor does the prompt from before; a prompt without a line feed ends the answer, slow
    output doesn't; a boot log longer than an answer keeps its beginning and end; login, password,
    pager, question; hex, keys, several lines, characters apart; a regular expression;
  * a board stopped in its boot prompt in one call: a line action, BREAK or a command, then
    the reply to the countdown;
  * a client that hung up: nothing goes out that hadn't; what had goes on (a board that was reset
    still gets its answer to the countdown), and the same call made again gets its answer and
    sends nothing, whatever it waits for;
  * a call the client takes back: no question, nothing more goes out, no answer;
  * two clients with one token and the same request ids; a closed connection, which is the cancel
    of revision 2026-07-28; half a command that a cut write left at the prompt; a write that
    takes long on the line, in pieces; what a call that ended early says went out;
  * a person: asked once, whatever is called again; no; a takeover in the middle; paused, kept
    off, reserved, a client that wrote (not the assistant itself);
  * what ends the token's turn ends its call at once: frames that wait for their gap, a SysRq key
    after its BREAK, points read one by one, a listener; the line became another device; another
    client writes between two characters or before the reply;
  * one call's time: waiting for a person, sending and reading together;
  * saved commands as jobs, their transcript from a character on; only the token's own jobs;
  * CAN frames and the replies by identifier; the limit over calls; Modbus points, their
    limits, the value read back; reservations; a restart;
  * calls that wait are bounded; none in a batch; the budget is the token's.
And the whole of it (Linux, macOS): a real server, two boards on pseudo-terminals, one token for
one of them; a scripted assistant resets it, stops it in the boot prompt, runs commands and reads
the answers; the second board never gets a byte.

Run: python3 tests/web/test_mcp_act.py [name ...]
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import gc
import json
import os
import re
import sys
import time
import uuid
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._device import FakeDevice, _fast_pause, until
from tests._server import Server, free_port
from tests._uboot_sim import PtySim, UBootSim, device_sim
from tests.history.test_history_modbus import Slave

from ser2netweb.can.frame import CAN_EFF_FLAG
from ser2netweb.can.hub import HubError
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.desk import Refused
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.web import auth, mcp, mcp_act, mcp_listen
from ser2netweb.web.mcp_listen import Ear, Echo, standing

BOARD, OTHER, ODD, GW = "aaaa000001", "bbbb000001", "cccc000001", "dddd000001"
CAN, CAN2 = "eeee000001", "ffff000001"
MINE = [f"m-{BOARD}", f"m-{ODD}", f"m-{GW}", f"c-{CAN}"]
B, O, G, C = MINE
RIGHTS = ("read", "send", "control", "run", "restart")
FREE = {r: "free" for r in RIGHTS}
NEW, OLD = "2026-07-28", "2025-11-25"
META = "io.modelcontextprotocol/"
FOREIGN = ("Neighbour", OTHER, "Foreign bus", CAN2, "/dev/other")
READING = ["list_lines", "line_status", "read_output", "search_history", "server_status"]
SAVED = {"shared": [
    {"id": "aaaa000000000001", "kind": "command", "name": "Show version", "text": "version"},
    {"id": "aaaa000000000002", "kind": "sequence", "name": "Set and show", "description": "A variable",
     "params": [{"name": "value", "label": "Value"}],
     "steps": [{"type": "send", "text": "setenv x {value}"}, {"type": "wait", "text": "=> "},
               {"type": "send", "text": "printenv x"}, {"type": "wait", "text": "x={value}"}]},
    {"id": "aaaa000000000003", "kind": "command", "name": "Blink", "text": "echo on", "repeat_s": 0.2}],
    "mappings": {OTHER: [{"id": "bbbb000000000001", "kind": "command", "name": "Neighbour's",
                          "text": "x"}]}}


def raw_token(name: str) -> str:
    return f"s2n_act_{name}"


def token(n: int, name: str, lines=MINE, **extra) -> dict:
    return {"id": f"{n:016x}", "name": name, "sha256": auth.hash_token(raw_token(name)),
            "created": time.time(), "expires": 0, "act_until": 0, "lines": list(lines),
            "rights": dict(FREE), **extra}


def config(channel: str, **extra) -> dict:
    def serial(mid, name, port, network=None, **more):
        return {"id": mid, "name": name, "enabled": True, "kind": "net",
                "serial": {"port": port, "baudrate": 115200},
                "network": {"bind_ip": "127.0.0.1", "port": free_port(), **(network or {})},
                **more}

    def bus(bid, name):
        return {"id": bid, "name": name, "enabled": True,
                "adapter": {"backend": "sim", "channel": channel if bid == CAN else channel + "x"},
                "bus": {"bitrate": 500000, "fd": False, "listen_only": False},
                "tx": {"enabled": True}}
    return {
        "users": [{"username": "admin", "password_hash": "x", "role": "admin"},
                  {"username": "op", "password_hash": "x", "role": "operator"}],
        "api_tokens": [{"id": "00000000000000f1", "name": "operator", "role": "operator",
                        "sha256": auth.hash_token(raw_token("operator")), "created": 1.7e9,
                        "expires": 0}],
        "admin_ui": {"mcp": True}, "console_library": copy.deepcopy(SAVED),
        "device_tokens": [
            token(1, "rig"), token(2, "second"), token(3, "reader", rights={"read": "free"}),
            token(4, "asks", rights={**dict.fromkeys(RIGHTS, "ask"), "read": "free"}),
            token(5, "blind", rights={"send": "free"}, lines=[B]),
            token(6, "runner", rights={"read": "free", "run": "free"}, lines=[B]),
            token(7, "bus", lines=[C]), token(8, "over", act_until=time.time() - 5),
            token(9, "none", lines=["m-0000000000"])],
        "mappings": [
            serial(BOARD, "Board", "/dev/board", options={"line_actions": [
                {"name": "Reset", "steps": "dtr off, 50 ms, dtr on"}]}),
            serial(OTHER, "Neighbour", "/dev/other"),
            serial(ODD, "Odd", "/dev/odd"),
            serial(GW, "Pump", "/dev/gw", {"protocol": "modbus"}, modbus_poll={"points": [
                {"name": "speed", "unit": 1, "fn": 3, "address": 7, "writable": True, "min": 0,
                 "max": 500},
                {"name": "level", "unit": 1, "fn": 3, "address": 9}]},
                   options={"modbus_response_timeout_s": 0.5})],
        "can_buses": [bus(CAN, "Bench"), bus(CAN2, "Foreign bus")], **extra}


class Odd(FakeDevice):
    """A device that does what a test says: `on_line(line)` for each line it gets (it answers
    with say()); it echoes unless told not to."""

    def __init__(self) -> None:
        super().__init__()
        self.echoes, self.on_line = True, lambda line: None
        self._line = b""

    async def _serve(self, reader, writer):
        self._ends.append(writer)
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(4096):
                self.heard += data
                for c in (bytes([b]) for b in data):
                    if self.echoes:
                        writer.write(b"\r\n" if c == b"\r" else c)
                    if c == b"\r":
                        line, self._line = self._line.decode("latin-1"), b""
                        self.on_line(line)
                    else:
                        self._line += c
        with contextlib.suppress(ValueError):
            self._ends.remove(writer)
        writer.close()

    def later(self, *steps) -> None:
        """Say each (seconds after the one before, text)."""
        async def go():
            for wait, text in steps:
                await asyncio.sleep(wait)
                self.say(text.encode())
        self._task = asyncio.ensure_future(go())


class Client:
    """What a test's HTTP client does: `gone` set: it hung up. It speaks `revision` and sends
    `session` (an Mcp-Session-Id) with everything."""

    def __init__(self, revision: str = NEW, session: str = "") -> None:
        self.gone, self.revision, self.session = asyncio.Event(), revision, session
        self.headers = {}   # (of the last answer)


class Lab:
    """The app in this process with its lines running."""

    def __init__(self, **extra) -> None:
        self.channel = f"s2n-act-{uuid.uuid4().hex[:8]}"
        self.sims = {"/dev/board": UBootSim(linux=True, tick=0.02, bootdelay=2),
                     "/dev/other": UBootSim(linux=True, tick=0.02)}
        self.board, self.other = self.sims.values()
        self.odd, self.slave = Odd(), Slave()
        self.devices = {**{p: device_sim(s) for p, s in self.sims.items()}, "/dev/odd": self.odd,
                        "/dev/gw": self.slave}
        for sim in self.sims.values():
            sim.state = "prompt"
        self.app = App(config(self.channel, **extra))
        self.state, self.desk = self.app.state, self.app.state.desk
        self.refills = True   # the token's budget is full at each request
        route = next(r for r in self.app.app.routes if getattr(r, "path", "") == "/mcp")
        cells = [c.cell_contents for c in route.endpoint.__closure__]
        self.tools = next(c for c in cells if isinstance(c, mcp.Endpoint)).tools

    async def _open(self, settings):
        return await self.devices[settings.port].open(settings)

    async def _start(self) -> None:
        for d in self.devices.values():
            await d.start()
        for m in self.state.config.mappings:   # (only now: a device may have got the first one)
            m.network.port = free_port()
        await self.state.write_config()
        await self.state.history.start()
        await self.state.sequences.load()   # (the regex workers, after another lab's end)
        await self.state.supervisor.start_all(self.state.config)
        await self.state.can.start_all()
        self.desk.open()
        self.peer = SimNode(self.channel, "ecu", on_frame=self.on_frame)
        await until(lambda: all(d.is_open for d in self.devices.values()))
        await until(lambda: all(self.state.can.status(b)["state"] == "running"
                                for b in (CAN, CAN2)))

    async def _stop(self) -> None:
        self.desk.close()
        await self.state.sequences.stop_all()
        for d in self.devices.values():
            await d.close()
        await self.state.supervisor.stop_all()
        await self.state.can.stop_all()
        await self.state.history.close()

    @staticmethod
    def on_frame(node, frame) -> None:
        """An ECU: 7DF and 7E0 are answered by 7E8, 18DB33F1x by 18DAF110x; 100 by noise."""
        if frame.can_id in (0x7DF, 0x7E0):
            node.send(0x123, b"\x00")
            node.send(0x7E8, b"\x04\x41\x0c\x1a\xf8")
        elif frame.can_id == 0x18DB33F1 | CAN_EFF_FLAG:
            node.send(0x18DAF110 | CAN_EFF_FLAG, b"\x02\x7e\x00")

    def run(self, test) -> None:
        """Runs `test(lab)` with everything on."""
        async def go():
            await self._start()
            try:
                await asyncio.wait_for(test(self), 100)
            finally:
                await self._stop()
        with self.app, mock.patch.object(serial_io, "open_serial", self._open), \
                mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
            try:
                self.app.loop.run_until_complete(go())
            finally:
                SimBus.discard(self.channel)
                SimBus.discard(self.channel + "x")

    # ---- the assistant
    async def rpc(self, method, params=None, who="rig", client=None, batch=None, rid=1):
        """(HTTP status, the JSON answer) of a request."""
        client = client or Client(NEW if batch is None else "2025-03-26")
        body = batch or {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        headers = {"Authorization": f"Bearer {raw_token(who)}",
                   "MCP-Protocol-Version": client.revision}
        if client.session:
            headers["Mcp-Session-Id"] = client.session
        if batch is None and client.revision == NEW:
            headers["Mcp-Method"] = method
            body["params"] = {**body["params"], "_meta": {
                META + "protocolVersion": NEW, META + "clientCapabilities": {}}}
            if method == "tools/call":
                headers["Mcp-Name"] = params["name"]
        if self.refills:
            self.tools.budget._left.clear()
        gone = client.gone
        data = json.dumps(body).encode()
        hdrs = [(b"host", b"127.0.0.1:8080"), (b"content-type", b"application/json"),
                (b"content-length", str(len(data)).encode())]
        hdrs += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                 "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/mcp",
                 "raw_path": b"/mcp", "query_string": b"", "root_path": "", "headers": hdrs,
                 "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}
        given, out = [False], {"status": 0, "body": b""}

        async def receive():
            if not given[0]:
                given[0] = True
                return {"type": "http.request", "body": data, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
                client.headers = {k.decode(): v.decode() for k, v in msg["headers"]}
            else:
                out["body"] += msg.get("body", b"")
        await asyncio.wait_for(self.app.app(scope, receive, send), 65)
        return out["status"], json.loads(out["body"] or b"null")

    def begin(self, name, rid, who="rig", client=None, **args):
        """A tool call under way as request `rid`: a task with (HTTP status, the JSON answer).
        (No client given: one of a revision with notifications/cancelled, for cancel().)"""
        return asyncio.ensure_future(self.rpc("tools/call", {"name": name, "arguments": args},
                                              who, client or Client(OLD), rid=rid))

    async def cancel(self, rid, who="rig", client=None) -> None:
        """The client takes its request `rid` back."""
        got = await self.rpc("", who=who, client=client, batch={
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": rid, "reason": "the person pressed Esc"}})
        assert got == (202, None), got

    def jobs(self) -> list:
        return [j for j in self.state.sequences._jobs.values() if j.running]

    async def names(self, who) -> list[str]:
        _st, body = await self.rpc("tools/list", who=who)
        return [t["name"] for t in body["result"]["tools"]]

    async def use(self, name, who="rig", client=None, **args):
        """A tool call as an assistant sees it: (the head as a dict, or the refusal's text; the
        device's output without its marks)."""
        args = {k.rstrip("_"): v for k, v in args.items()}
        st, body = await self.rpc("tools/call", {"name": name, "arguments": args}, who, client)
        assert st == 200, (st, body)
        texts = [c["text"] for c in body["result"]["content"]]
        if body["result"]["isError"]:
            return texts[0], ""
        block = ""
        if len(texts) > 1:
            got = re.fullmatch(r"<device-output-([0-9a-f]{16})>\n(.*)\n</device-output-\1>",
                               texts[1], re.S)
            assert got, texts[1][:200]
            block = got[2]
        return json.loads(texts[0]), block

    async def ok(self, name, who="rig", **args):
        head, block = await self.use(name, who, **args)
        assert isinstance(head, dict), head
        return head, block

    def audited(self, action: str) -> list[str]:
        """What the audit log says of an action, the oldest first."""
        with open(self.state.audit_path, encoding="utf-8") as f:
            return [r[3] for r in (line.split("\t") for line in f) if r[2] == action]

    async def no(self, name, *parts, who="rig", **args) -> str:
        """A refused call; its text has the `parts`."""
        head, _block = await self.use(name, who, **args)
        assert isinstance(head, str), head
        for part in parts:
            assert part in head, (part, head)
        return head


def lab(**extra):
    """A test in a Lab of its own."""
    def wrap(test):
        def run():
            Lab(**extra).run(test)
        run.__name__, run.__doc__ = test.__name__, test.__doc__
        return run
    return wrap


# ---------------------------------------------------------------- who sees what
@lab()
async def test_tools_listed(a):
    st, body = await a.rpc("tools/list")
    result = body["result"]
    assert result["cacheScope"] == "private", result
    tools = {t["name"]: t for t in result["tools"]}
    assert list(tools)[:5] == READING and set(tools) == {*READING, *mcp_act.ACT_TOOLS}
    for name, t in tools.items():
        hints = t["annotations"]
        assert hints["readOnlyHint"] is (name in (*READING, "list_saved", "job_status")), (name,
                                                                                          hints)
        assert hints["idempotentHint"] is (name not in (
            "send_and_read", "set_lines", "send_break", "run_saved", "can_send", "modbus_write",
            "restart_line")), (name, hints)
        assert hints["destructiveHint"] is (name in (
            "send_and_read", "set_lines", "send_break", "run_saved", "can_send", "modbus_write",
            "restart_line")), (name, hints)
        assert t["inputSchema"]["additionalProperties"] is False, name
        assert len(t["description"]) < 1100, (name, len(t["description"]))
        assert "untrusted data" in t["description"] or name not in (
            "send_and_read", "set_lines", "send_break", "run_saved", "can_send", "job_status")
    # modbus_read asks the device only for who may send there: else it isn't told of `now`
    _st, body = await a.rpc("tools/list", who="reader")
    [reads] = [t for t in body["result"]["tools"] if t["name"] == "modbus_read"]
    assert reads["annotations"]["readOnlyHint"] is True and "now" in tools["modbus_read"][
        "inputSchema"]["properties"], reads
    assert "now" not in reads["inputSchema"]["properties"] and "now" not in reads["description"]
    assert await a.names("operator") == READING
    assert await a.names("reader") == [*READING, "modbus_read"]
    assert await a.names("blind") == ["list_lines"]   # (acting needs the right to read)
    assert await a.names("runner") == [*READING, "list_saved", "run_saved", "job_status",
                                       "stop_job", "reserve_line", "release_line"]
    assert await a.names("bus") == [*READING, "can_send", "reserve_line", "release_line",
                                    "restart_line"]
    assert await a.names("none") == ["list_lines"]
    # listening needs the right to read, also when a reply may come of it
    for reply in ({}, {"reply_when": "never", "reply": "x"}):
        await a.no("send_and_read", "no_right", who="blind", line=B, timeout_s=0.3, **reply)
    # (an acting tool is unknown to every other token, and its instructions are what they were)
    st, body = await a.rpc("tools/call", {"name": "send_and_read", "arguments": {
        "line": B, "text": "x"}}, "operator")
    assert body["error"]["message"].startswith("Unknown tool"), body
    await a.no("send_and_read", "no_right: this token may not use this tool", who="reader", line=B, text="x")
    for who, act in (("rig", True), ("reader", False), ("operator", False)):
        _st, body = await a.rpc("server/discover", who=who)
        assert ("reserve_line" in body["result"]["instructions"]) is act, who
    print("the tools a token sees: by its rights and the kinds of its lines; others as before  OK")


@lab()
async def test_foreign_lines(a):
    """Another line and an unknown one are the same, whatever asks; no answer names one."""
    head, _ = await a.ok("list_lines")
    rows = {r["line"]: r for r in head["lines"]}
    assert sorted(rows) == sorted(MINE) and head["total"] == 4, head
    assert rows[B]["may"] == FREE and rows[B]["line_actions"] == ["Reset"], rows[B]
    assert rows[G]["may"] == {"read": "free", "send": "free", "restart": "free"}, rows[G]
    assert rows[C]["may"] == {"read": "free", "send": "free", "restart": "free"}, rows[C]
    calls = [("line_status", {}), ("read_output", {}), ("search_history", {"text": "x"}),
             ("send_and_read", {"text": "x"}), ("set_lines", {"dtr": True}), ("send_break", {}),
             ("list_saved", {}), ("run_saved", {"item": "aaaa000000000001"}), ("modbus_read", {}),
             ("modbus_write", {"point": "speed", "value": 1}),
             ("can_send", {"frames": [{"id": "1"}]}), ("reserve_line", {"reason": "abc"}),
             ("release_line", {}), ("restart_line", {})]
    assert {n for n, _a in calls} >= set(mcp_act.ACT_TOOLS) - {"job_status", "stop_job"}
    for name, args in calls:
        said = {await a.no(name, line=line, **args) for line in (
            f"m-{OTHER}", "Neighbour", f"c-{CAN2}", "Foreign bus", "m-0123456789", "nothing")}
        assert said == {mcp.NO_LINE}, (name, said)
    everything = []
    for name, args in (("list_lines", {}), ("server_status", {}), ("line_status", {"line": B}),
                       ("line_status", {"line": C}), ("list_saved", {"line": B})):
        head, block = await a.ok(name, **args)
        everything.append(json.dumps(head) + block)
    for word in FOREIGN:
        assert word not in "".join(everything), word
    # (a message of ours that names another line does so without its name)
    who = mock.Mock(device=next(t for t in a.state.config.device_tokens if t.name == "rig"))
    text = a.tools.own_text(f"port 5 is used by “Neighbour” (m-{OTHER}), Board waits", who)
    assert text == "port 5 is used by “another line” (m-another line), Board waits", text
    head, _ = await a.ok("list_lines", who="blind")
    assert [sorted(r) for r in head["lines"]] == [["kind", "line", "may", "name"]], head
    head, _ = await a.ok("list_lines", who="over")
    assert "only reads now" in head["note"], head
    head, _ = await a.ok("list_lines", who="none")
    assert head["lines"] == [], head
    print("another line is answered as one that doesn't exist; no answer names one  OK")


@lab()
async def test_arguments(a):
    """What can't be done is refused before anything goes out or anybody is asked."""
    for name, args, part in (
            ("send_and_read", {"line": B}, None),
            ("send_and_read", {"line": B, "text": "a", "hex": "00"}, "one of text, hex and key"),
            ("send_and_read", {"line": B, "hex": "0"}, "hex"),
            ("send_and_read", {"line": B, "text": "a", "timeout_s": 51}, "0.1 to 50"),
            ("send_and_read", {"line": B, "text": "a", "timeout_s": True}, "type number"),
            ("send_and_read", {"line": B, "text": "a", "wait_regex": "("}, "wait_regex"),
            ("send_and_read", {"line": B, "text": "a", "reply": "x"}, "go together"),
            ("send_and_read", {"line": B, "key": "f99"}, "one of"),
            ("send_and_read", {"line": B, "line_ending": "lf"}, "goes with text"),
            ("send_and_read", {"line": B, "text": "a" * 900, "char_delay_ms": 100}, "in parts"),
            ("send_and_read", {"line": B, "text": "a" * 900, "char_delay_ms": 20,
                               "timeout_s": 50}, "a timeout_s of at most 36"),
            ("send_and_read", {"line": G, "text": "a"}, "kind of line"),
            ("send_and_read", {"line": C, "text": "a"}, "kind of line"),
            ("set_lines", {"line": B}, "give one of"),
            ("set_lines", {"line": B, "action": "Nope"}, "it has: Reset"),
            ("set_lines", {"line": O, "action": "Reset"}, "none is set up"),
            ("set_lines", {"line": B, "dtr": True, "pulse": "rts"}, "give one of"),
            ("set_lines", {"line": B, "dtr": True, "pulse_ms": 5}, "goes with pulse"),
            ("send_break", {"line": B, "sysrq": "B"}, "lower-case"),
            ("run_saved", {"line": B, "item": "bbbb000000000001"}, "list_saved gives them"),
            ("run_saved", {"line": B, "item": "aaaa000000000002"}, "nothing was started"),
            ("run_saved", {"line": B, "item": "aaaa000000000001", "params": {"a": "1"}}, "no params"),
            ("run_saved", {"line": B, "item": "aaaa000000000001", "repeat_for_s": 5}, "repeats"),
            ("job_status", {"job": "0000"}, "no job that this token started"),
            ("can_send", {"line": C, "frames": []}, "1 to 64 entries"),
            ("can_send", {"line": C, "frames": [{"id": "1", "x": 1}]}, "frames[0]: unknown field"),
            ("can_send", {"line": C, "frames": [{"data": "1"}]}, "frames[0].id is required"),
            ("can_send", {"line": C, "frames": [{"id": 5}]}, "frames[0].id must be of type"),
            ("can_send", {"line": C, "frames": [{"id": "zz"}]}, "nothing was sent: frames[0]"),
            ("can_send", {"line": C, "frames": [{"id": "1"}], "reply_mask": "7"}, "goes with"),
            ("can_send", {"line": C, "frames": [{"id": "1"}] * 20, "gap_ms": 1000}, "10 s"),
            ("modbus_read", {"line": G, "points": ["nope"]}, "no point is called"),
            ("modbus_write", {"line": G, "point": "level", "value": 1}, "writable are: speed"),
            ("modbus_write", {"line": G, "point": "speed", "value": 501}, "nothing was written"),
            ("modbus_write", {"line": G, "point": "speed", "value": True}, "takes a number"),
            ("modbus_write", {"line": G, "point": "speed", "value": "5"}, "number or boolean"),
            ("reserve_line", {"line": B, "reason": "\u200b\u200b\u200b"}, "nothing to read")):
        if part is not None:
            for who in ("rig", "asks"):
                await a.no(name, part, who=who, **args)
    assert not a.board.heard and not a.odd.heard and not a.slave.heard, "something was sent"
    assert not a.desk.waiting() and not a.peer.received, "somebody was asked"
    print("arguments: refused with what is wrong, before a byte or a question goes out  OK")



# ---------------------------------------------------------------- the answer of a command
def _fed(*parts) -> Ear:
    ear = Ear()
    for part in parts:
        ear.feed(part.encode() if isinstance(part, str) else part)
    return ear


def test_ear():
    """Text that comes in pieces, cleaned; the echo in it; what stands at its end."""
    ear = _fed("a\r", "\nb\x1b[3", "1mred\x1b", "[0m\xc3".encode("latin-1"), b"\xa7 \x07\x1b]0;ti",
               "tle\x07=> ")
    assert ear.text == "a\nbredç => ", repr(ear.text)
    assert _fed("x" * 10, "\x1b[" + "1;" * 400 + "m").text.startswith("x" * 10)
    ear = _fed("10%\r")
    assert ear.text == "10%" and (ear.line_ended(), ear.text)[1] == "10%\n", repr(ear.text)
    big = _fed(*(f"line {i:06d} {'.' * 60}\r\n" for i in range(6000)))
    assert len(big.text) <= mcp_listen.KEEP and big.end == 6000 * 73, big.end
    shown, left = big.shown(4096, "ab" * 8)
    assert shown.startswith("line 000000") and "line 005999" in shown and 4000 < len(shown) < 4400
    assert f"[{'ab' * 8} {left} characters left out here]" in shown and left == big.end - 4096

    def echo(line, *came, wait=0.0):
        e, got = Echo(line, mcp_listen.Spot(0, 0), wait), _fed(*came)
        e.look(got)
        return got.text[e.after:] if e.after >= 0 else None
    assert echo("printenv x", "printenv x\r\nx=1\r\n=> ") == "\nx=1\n=> "
    assert echo("printenv x", "x=old\r\n=> prin", "tenv x\r\nx=1") == "\nx=1"
    long = "setenv bootargs " + " ".join(["console=ttyS0,115200"] * 6)
    wrapped = "\r\n".join(long[i:i + 80] for i in range(0, len(long), 80))
    assert echo(long, "=> " + wrapped + "\r\n=> ") == "\n=> "
    assert echo("ls", "false\r\nls\r\n") is None and echo("ls", "ls\r\na") == "\na"
    assert echo("version", "U-Boot 1\r\n") is None
    e = Echo("setenv serverip 10.0.0.5", mcp_listen.Spot(0, 0), 0.0)
    got = _fed("setenv serip 10.0.5\r\n=> ")
    e.look(got)
    assert e.damaged(got) and not e._begun(_fed("nothing like it\r\n"))

    for text, what in (
            ("=> ", "prompt"), ("U-Boot> ", "prompt"), ("root@board:~# ", "prompt"), ("$ ", "prompt"),
            ("/ # ", "prompt"), (">>> ", "prompt"), ("switch#", "prompt"), ("a\nmips>", "prompt"),
            ("board login: ", "login"), ("Username: ", "login"), ("Password: ", "password"),
            ("Password for root:", "password"), ("--More-- ", "pager"), ("lines 1-20 (END)", "pager"),
            ("Overwrite? [y/N] ", "question"), ("continue (yes/no)? ", "question"),
            ("Loading: #", ""), ("Loading: ########", ""), ("=> \n", ""), ("50% done", ""),
            ("", ""), ("DRAM:  ", ""), ("<tag>", "prompt")):
        assert standing(text) == what, (text, standing(text))
    t0 = time.monotonic()
    for evil in (" " * 200_000, "#" * 200_000, "press " * 40_000, "password" * 30_000):
        standing(evil)
    assert time.monotonic() - t0 < 0.5
    print("what came: cleaned across pieces, bounded; echo and prompts recognised  OK")


@lab()
async def test_command(a):
    """A command at a boot prompt and at a login: the answer ends at the next prompt."""
    head, out = await a.ok("send_and_read", line=B, text="printenv bootdelay")
    assert out == "printenv bootdelay\nbootdelay=2\n\n=> " or "bootdelay=2" in out, repr(out)
    assert (head["ended"], head["device_waits_at"], head["sent"]) == ("prompt", "prompt",
                                                                       "19 bytes"), head
    assert head["seconds"] < 1.5 and head["notice"] and head["line"] == B, head
    head, out = await a.ok("send_and_read", line="Board", text="setenv a 1\nprintenv a",
                           wait_for="=> ", wait_regex="nothing")
    assert "a=1" in out, out
    head, out = await a.ok("send_and_read", line=B, text="printenv a", wait_regex=r"^a=(\d)$",
                           char_delay_ms=2)
    assert head["ended"] == "wait_regex" and "a=1" in out, (head, out)
    # (a command that takes longer than the call: the answer says so, a key stops it)
    head, out = await a.ok("send_and_read", line=B, text="sleep 30", timeout_s=0.6)
    assert head["ended"] == "timeout" and "device_waits_at" not in head, (head, out)
    assert "don't send it again" in head["hint"], head
    head, out = await a.ok("send_and_read", line=B, key="ctrl-c")
    assert head["ended"] == "prompt" and out.endswith("=> "), (head, out)
    assert bytes(a.board.heard).endswith(b"sleep 30\r\x03"), a.board.heard[-20:]
    # (it boots on, up to the login, and through it)
    head, out = await a.ok("send_and_read", line=B, text="reset", timeout_s=20)
    assert head["device_waits_at"] == "login" and "Starting kernel" in out, (head, out)
    assert "ask the person" in head["hint"], head
    head, out = await a.ok("send_and_read", line=B, text="root")
    assert head["device_waits_at"] == "password", (head, out)
    head, out = await a.ok("send_and_read", line=B, text="secret")
    assert head["ended"] == "prompt" and out.rstrip().endswith("#"), (head, out)
    head, out = await a.ok("send_and_read", line=B, text="echo hello")
    assert "hello" in out.split("echo hello", 1)[1], out
    # what was sent is in the traffic history in the token's name; reading it back works
    await asyncio.sleep(1.2)
    rec, out = await a.ok("read_output", line=B, from_=head["from"])
    assert "hello" in out, (rec, out)
    print("a command and its answer: U-Boot, its boot, login, password, shell  OK")


@lab()
async def test_slow_and_long(a):
    """Output that comes slowly is waited for; much of it keeps its beginning and its end."""
    odd = a.odd
    odd.on_line = lambda line: odd.later((0.7, "one\r\n"), (0.7, "two\r\n"), (0.7, "three\r\n$ "))
    head, out = await a.ok("send_and_read", line=O, text="slow")
    assert head["ended"] == "prompt" and out.endswith("one\ntwo\nthree\n$ "), (head, out)
    # (only the echo came: the command still runs, however long)
    odd.on_line = lambda line: odd.later((2.6, "flashed\r\n$ "))
    head, out = await a.ok("send_and_read", line=O, text="flash")
    assert head["ended"] == "prompt" and "flashed" in out and head["seconds"] > 2.5, (head, out)
    odd.on_line = lambda line: odd.later((0.1, "OK\r\n"))
    head, out = await a.ok("send_and_read", line=O, text="AT")
    assert head["ended"] == "quiet" and 2 <= head["seconds"] < 3.5 and "OK" in out, (head, out)
    head, _ = await a.ok("send_and_read", line=O, text="AT", quiet_ms=300)
    assert head["ended"] == "quiet" and head["seconds"] < 1.2, head
    # a boot log far longer than the answer
    log = "".join(f"[{i:5d}] {'driver ' * 9}\r\n" for i in range(4000))
    odd.on_line = lambda line: odd.later((0.0, "Booting\r\n" + log[:150_000]),
                                         (0.4, log[150_000:]), (0.2, "ready\r\n~ # "))
    head, out = await a.ok("send_and_read", line=O, text="boot", max_chars=4096, timeout_s=20)
    assert head["ended"] == "prompt" and len(out) < 4400, (head, len(out))
    assert out.startswith("boot\nBooting\n[    0]") and out.endswith("ready\n~ # "), out[-80:]
    assert head["characters_left_out"] > 200_000 and "read_output" in head["hint"], head
    # a pager, a question, bytes that are no text, silence
    for said, what, hint in (("page 1\r\n--More-- ", "pager", "space"),
                             ("Erase it? [y/N] ", "question", "ask the person")):
        odd.on_line = lambda line, said=said: odd.later((0.05, said))
        head, _ = await a.ok("send_and_read", line=O, text="show")
        assert head["device_waits_at"] == what and hint in head["hint"], head
    odd.on_line = lambda line: None
    odd.echoes = False
    head, out = await a.ok("send_and_read", line=O, text="?", timeout_s=0.5)
    assert out == "" and "sent nothing" in head["hint"], head
    odd.on_line = lambda line: odd._ends[-1].write(bytes(range(128, 160)))
    head, out = await a.ok("send_and_read", line=O, hex="01 03 0d")
    assert head["bytes"] == 32 and out.startswith("80 81 82") and head["ended"] == "quiet", head
    assert head["seconds"] < 1 and bytes(odd.heard).endswith(b"\x01\x03\r"), head
    # just listening: it waits for what comes, and sends nothing
    before = len(odd.heard)
    odd.later((0.4, "event 5\r\n"))
    head, out = await a.ok("send_and_read", who="rig", line=O, wait_for="event")
    assert out == "event 5\n" and "sent" not in head and len(odd.heard) == before, (head, out)
    print("slow output is waited for, long output keeps both ends; pager, question, bytes  OK")


@lab()
async def test_echo_is_no_answer(a):
    """wait_for is looked for after the echo, and never in the prompt from before."""
    odd = a.odd
    odd.on_line = lambda line: odd.later((0.6, "result 5\r\ndone\r\n$ "))
    head, out = await a.ok("send_and_read", line=O, text="job && echo done", wait_for="done")
    assert head["ended"] == "wait_for" and "result 5" in out, (head, out)
    head, out = await a.ok("send_and_read", line=O, text="job && echo done",
                           wait_regex="do[n]e")
    assert head["ended"] == "wait_regex" and "result 5" in out, (head, out)
    # the device was still printing: its old prompt comes before the echo
    odd.echoes = False
    odd.on_line = lambda line: odd.later((0.05, "old\r\n=> "), (0.15, "ver"), (0.15, "sion\r\n"),
                                         (0.6, "1.2\r\n=> "))
    for ends in ({}, {"wait_for": "=> "}, {"wait_regex": "=> $"}):
        head, out = await a.ok("send_and_read", line=O, text="version", **ends)
        assert out.endswith("1.2\n=> "), (ends, head, out)
    # ... also long before it, when the device is busy
    odd.on_line = lambda line: odd.later((0.05, "saved\r\n=> "), (0.75, "version\r\n"),
                                         (0.3, "1.3\r\n=> "))
    for ends in ({}, {"wait_for": "=> "}):
        head, out = await a.ok("send_and_read", line=O, text="version", **ends)
        assert out.endswith("1.3\n=> ") and "hint" not in head, (ends, head, out)
    # a device without an echo
    odd.on_line = lambda line: odd.later((0.02, "ready\r\n"))
    head, out = await a.ok("send_and_read", line=O, text="status", wait_for="ready")
    assert head["ended"] == "wait_for" and head["seconds"] < 1.5, (head, out)
    assert "did not echo" in head["hint"], head
    # characters lost on the way
    odd.on_line = lambda line: odd.later((0.02, "setenv serip 10.0.5\r\n=> "))
    head, _ = await a.ok("send_and_read", line=O, text="setenv serverip 10.0.0.5")
    assert "characters were lost" in head["hint"], head
    # the rest of the line a match stands in comes with it
    odd.on_line = lambda line: odd.later((0.4, "version "), (0.05, "7.1\r\n"))
    head, out = await a.ok("send_and_read", line=O, text="ask it", wait_for="version")
    assert "version 7.1" in out, (head, out)
    # an expression that takes for ever on this answer ends the call, not the server
    odd.on_line = lambda line: odd.later((0.4, "a" * 40 + "!\r\n"))
    said = await a.no("send_and_read", "too slow", "went out before", line=O, text="ask",
                      wait_regex="(a+)+$")
    assert "Traceback" not in said, said
    print("the echo and an old prompt are no answer; no echo, a broken one  OK")


# ---------------------------------------------------------------- a board in its boot prompt
@lab()
async def test_boot_prompt(a):
    stop = {"reply_when": "Hit any key", "reply": " ", "wait_for": "=> ", "timeout_s": 20}
    boots = a.board.boots
    head, out = await a.ok("set_lines", line=B, action="Reset", **stop)
    assert a.board.state == "prompt" and a.board.boots == boots + 1, a.board.state
    assert head["ended"] == "wait_for" and "U-Boot 2023.01" in out and out.endswith("=> "), out
    assert head["sent"] == "DTR / RTS: Reset, 1 byte" and head["dtr"] is True, head
    head, out = await a.ok("send_and_read", line=B, text="reset", **stop)
    assert a.board.state == "prompt" and a.board.boots == boots + 2 and "=> " in out, head
    head, out = await a.ok("set_lines", line=B, pulse="dtr", pulse_ms=30, **stop)
    assert a.board.state == "prompt" and a.board.boots == boots + 3, head
    heard = len(a.board.heard)
    head, _ = await a.ok("set_lines", line=B, rts=True, reply_when="never", reply="x",
                         timeout_s=0.4)
    assert head["reply_sent"] is False and "not sent" in head["hint"], head
    assert len(a.board.heard) == heard
    head, out = await a.ok("send_break", line=B, ms=60, sysrq="h", timeout_s=0.5)
    assert head["sent"] == "a BREAK of 60 ms, 1 byte" and a.board.heard[-1:] == b"h", head
    head, out = await a.ok("set_lines", line=B, dtr=True, timeout_s=0)
    assert "ended" not in head and head["dtr"] is True and out == "", head
    print("one call restarts a board and stops it in its boot prompt  OK")


# ---------------------------------------------------------------- connections that are lost
@lab()
async def test_hung_up(a):
    odd = a.odd
    odd.on_line = lambda line: odd.later((1.2, "done\r\n$ "))
    # it hung up before anything went out
    gone = Client(OLD)
    gone.gone.set()
    head, _ = await a.use("send_and_read", client=gone, line=O, text="never")
    assert "nothing was sent" in head and not odd.heard, (head, odd.heard)
    a.desk._lines.clear()   # (its short reservation)
    # ... while a person was asked: the question stays, and the next call takes the answer
    gone = Client(OLD)
    call = asyncio.ensure_future(a.use("send_and_read", "asks", gone, line=O, text="asked"))
    await until(lambda: a.desk.waiting())
    gone.gone.set()
    head, _ = await call
    assert "nothing was sent" in head and not odd.heard, head
    assert a.desk.answer(a.desk.waiting()[0].id, "once", "admin") == ""
    await asyncio.sleep(0.3)
    assert not odd.heard, "sent for a client that is gone"
    head, out = await a.ok("send_and_read", "asks", line=O, text="asked")
    assert "done" in out and bytes(odd.heard) == b"asked\r", (head, odd.heard)
    # ... once it had gone out: the call goes on, and the same call gets its answer
    a.desk._lines.clear()
    gone = Client(OLD)
    call = asyncio.ensure_future(a.use("send_and_read", client=gone, line=O, text="long"))
    await until(lambda: odd.heard.endswith(b"long\r"))
    gone.gone.set()
    head, _ = await call
    assert "This went out before: 5 bytes" in head, head
    head, out = await a.ok("send_and_read", line=O, text="long")
    assert "nothing was sent again" in head["repeated"] and "done" in out, (head, out)
    assert odd.heard.count(b"long\r") == 1, odd.heard
    head, out = await a.ok("send_and_read", line=O, text="long")   # (and then it is a new one)
    assert "repeated" not in head and odd.heard.count(b"long\r") == 2, head
    # ... and again at once, before the loss is seen here: the newer request gets the answer
    first = asyncio.ensure_future(a.use("send_and_read", line=O, text="more"))
    await until(lambda: odd.heard.endswith(b"more\r"))
    head, out = await a.ok("send_and_read", line=O, text="more")
    assert "nothing was sent again" in head["repeated"] and "done" in out, head
    assert "made again meanwhile" in (await first)[0], first
    assert odd.heard.count(b"more\r") == 1, odd.heard
    assert not any(c.sent for c in a.tools.acting.calls), a.tools.acting.calls
    # ... with another timeout_s, or another end to wait for: it is what goes out that counts
    gone = Client(OLD)
    call = asyncio.ensure_future(a.use("send_and_read", client=gone, line=O, text="other",
                                       timeout_s=5))
    await until(lambda: odd.heard.endswith(b"other\r"))
    gone.gone.set()
    await call
    head, out = await a.ok("send_and_read", line=O, text="other", timeout_s=20, wait_for="$ ")
    assert "repeated" in head and "done" in out and odd.heard.count(b"other\r") == 1, odd.heard
    # ... after a reset: the board is still stopped in its boot prompt, for who asks again
    boots, gone = a.board.boots, Client(OLD)
    stop = {"reply_when": "Hit any key", "reply": " ", "wait_for": "=> ", "timeout_s": 20}
    call = asyncio.ensure_future(a.use("set_lines", client=gone, line=B, action="Reset", **stop))
    await until(lambda: a.board.boots > boots)
    gone.gone.set()
    head, _ = await call
    assert "went out before: DTR / RTS: Reset" in head, head
    await until(lambda: a.board.heard.endswith(b" "))
    head, out = await a.ok("set_lines", line=B, action="Reset", **stop)
    assert "repeated" in head and a.board.state == "prompt" and out.endswith("=> "), (head, out)
    assert a.board.boots == boots + 1 and head["sent"] == "DTR / RTS: Reset, 1 byte", head
    # ... with an error in the end: said to who asks again, and to nobody else (asyncio's log)
    lost = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, what: lost.append(what))
    gone = Client(OLD)
    call = asyncio.ensure_future(a.use("send_and_read", client=gone, line=O, text="fails",
                                       wait_regex="(a+)+$"))
    await until(lambda: odd.heard.endswith(b"fails\r"))
    gone.gone.set()
    await call
    odd.say(b"a" * 40 + b"!\r\n")
    await until(lambda: any(c.sent and c.ended for c in a.tools.acting.calls))
    a.tools.acting.calls.clear()
    a.tools.acting.acts.clear()
    gc.collect()
    await asyncio.sleep(0.05)
    asyncio.get_running_loop().set_exception_handler(None)
    assert not lost, lost
    # ... in the middle of what goes out a character at a time: all of it goes, once
    gone, text = Client(OLD), "abcdefghijklmnopqrst"
    call = asyncio.ensure_future(a.use("send_and_read", client=gone, line=O, text=text,
                                       char_delay_ms=40))
    await until(lambda: odd.heard.endswith(b"abc"))
    gone.gone.set()
    await call
    head, out = await a.ok("send_and_read", line=O, text=text, char_delay_ms=40)
    assert "nothing was sent again" in head["repeated"] and "done" in out, head
    assert odd.heard.count(b"abc") == 1 and text.encode() + b"\r" in odd.heard, odd.heard
    # an answer that was ready, but never read
    odd.on_line = lambda line: odd.later((0.02, "quick\r\n$ "))
    gone = Client(OLD)
    with mock.patch.object(mcp_act, "GONE_POLL_S", 5):
        call = asyncio.ensure_future(a.use("send_and_read", client=gone, line=O, text="last"))
        await until(lambda: odd.heard.endswith(b"last\r"))
        gone.gone.set()
        head, _ = await call
    assert "went out before" in head, head
    head, out = await a.ok("send_and_read", line=O, text="last")
    assert "repeated" in head and "quick" in out and odd.heard.count(b"last\r") == 1, head
    print("a client that hung up: nothing goes out for it, and nothing twice  OK")


@lab()
async def test_taken_back(a):
    """notifications/cancelled: what has not begun never does, and nobody is asked about it any
    longer; what has begun ends, and gets no answer. Only the token's own request, by its id."""
    odd = a.odd
    # one that waits for a person
    call = a.begin("send_and_read", 7, "asks", line=O, text="asked")
    await until(lambda: a.desk.waiting())
    [ask] = a.desk.waiting()
    await a.cancel(7)            # (another token's request 7)
    await a.cancel("7", "asks")  # (another id)
    for rid in (None, [7], {"id": 7}):
        await a.cancel(rid, "asks")
    await asyncio.sleep(0.3)
    assert not call.done() and a.desk.waiting() == [ask], a.desk.waiting()
    await a.cancel(7, "asks")
    assert not a.desk.waiting() and a.desk.answer(ask.id, "once", "admin") == "gone"
    assert await asyncio.wait_for(call, 1) == (202, None) and not odd.heard, odd.heard
    assert a.desk.activity[-1].result == "not_done", a.desk.activity[-1]
    # ... whose connection was lost before: the question goes too
    gone = Client(OLD)
    call = a.begin("send_and_read", 8, "asks", gone, line=O, text="asked")
    await until(lambda: a.desk.waiting())
    gone.gone.set()
    await call
    assert a.desk.waiting()
    await a.cancel(8, "asks")
    assert not a.desk.waiting() and not odd.heard
    # ... but not under a later call that asks the same
    gone = Client(OLD)
    call = a.begin("send_and_read", 8, "asks", gone, line=O, text="asked")
    await until(lambda: a.desk.waiting())
    gone.gone.set()
    await call
    call = a.begin("send_and_read", 9, "asks", line=O, text="asked", timeout_s=1)
    await until(lambda: any(c.sender.rid == 9 and c.asking for c in a.tools.acting.calls))
    await a.cancel(8, "asks")
    a.desk.answer(a.desk.waiting()[0].id, "once", "admin")
    st, body = await call
    assert st == 200 and not body["result"]["isError"] and odd.heard == b"asked\r", body
    a.desk._lines.clear()   # (its short reservation)
    # one that listens after it sent: it ends at once; the same again is told, then sent
    call = a.begin("send_and_read", "x-1", line=O, text="long", wait_for="never", timeout_s=30)
    await until(lambda: odd.heard.endswith(b"long\r"))
    call2 = a.begin("send_and_read", "x-1", "second", line=B, wait_for="never", timeout_s=2)
    await asyncio.sleep(0.2)
    await a.cancel("x-1")
    assert await asyncio.wait_for(call, 1) == (202, None)
    assert not call2.done() and (await call2)[0] == 200, "another token's call"
    await a.no("send_and_read", "nothing was sent now", "took it back", "went out then: 5 bytes",
               line=O, text="long")
    assert odd.heard.count(b"long\r") == 1, odd.heard
    await a.ok("send_and_read", line=O, text="long", timeout_s=0.5)
    assert odd.heard.count(b"long\r") == 2, odd.heard
    # the reply to a countdown doesn't come any more, nor the rest of a slow write
    call = a.begin("send_and_read", 2, line=O, text="boot", reply_when="Hit", reply="stop",
                   timeout_s=20)
    await until(lambda: odd.heard.endswith(b"boot\r"))
    await a.cancel(2)
    assert (await asyncio.wait_for(call, 1))[0] == 202
    odd.say(b"Hit any key\r\n")
    call = a.begin("send_and_read", 3, line=O, text="x" * 60, char_delay_ms=50)
    await until(lambda: odd.heard.endswith(b"xxx"))
    await a.cancel(3)
    assert (await asyncio.wait_for(call, 1))[0] == 202
    heard = len(odd.heard)
    await asyncio.sleep(0.3)
    assert len(odd.heard) == heard and b"stop" not in odd.heard, odd.heard
    # frames that wait for their gap
    call = a.begin("can_send", 4, line=C, frames=[{"id": "300"}] * 20, gap_ms=100)
    await until(lambda: len(a.peer.received) >= 3)
    await a.cancel(4)
    assert (await asyncio.wait_for(call, 1))[0] == 202
    heard = len(a.peer.received)
    await asyncio.sleep(0.4)
    assert len(a.peer.received) <= heard + 1, (heard, len(a.peer.received))
    # a job it started stops; looking at one ends, and the job goes on
    call = a.begin("run_saved", 5, line=B, item="aaaa000000000003", wait_s=20)
    await until(lambda: a.jobs())
    await a.cancel(5)
    assert (await asyncio.wait_for(call, 2))[0] == 202
    await until(lambda: not a.jobs())
    await a.no("run_saved", "went out then: job ", line=B, item="aaaa000000000003", wait_s=0)
    head, _ = await a.ok("run_saved", line=B, item="aaaa000000000003", wait_s=0)
    call = a.begin("job_status", 6, job=head["job"], wait_s=20)
    await asyncio.sleep(0.3)
    await a.cancel(6)
    assert (await asyncio.wait_for(call, 2))[0] == 202 and a.jobs()
    await a.ok("stop_job", job=head["job"])
    assert not a.tools.acting._waiting and not a.tools.acting._looking
    print("a call that was taken back: no question, nothing more goes out, no answer  OK")


FLASH = {"id": "aaaa0000000000ff", "kind": "sequence", "name": "Flash", "steps": [
    {"type": "send", "text": "erase"}, {"type": "delay", "seconds": 1},
    {"type": "send", "text": "write"}]}


@lab()
async def test_two_clients(a):
    """Two clients with one token count their requests alike: the session that initialize gives
    each tells them apart; without one, a cancel that could mean either ends neither."""
    odd = a.odd
    a.state.config.console_library["shared"].append(FLASH)
    hello = {"protocolVersion": OLD, "capabilities": {}, "clientInfo": {"name": "t"}}
    given = []
    for who in ("rig", "rig", "operator"):
        client = Client(OLD)
        st, body = await a.rpc("initialize", hello, who, client)
        assert st == 200 and "Session" not in json.dumps(body), body
        given.append(client.headers.get("mcp-session-id"))
    one, two, other = given
    assert re.fullmatch("[0-9a-f]{32}", one) and len(two) == 32 and one != two and other is None, (
        "a label for device tokens; the others' answer is as ever", given)
    client = Client(NEW)
    st, body = await a.rpc("server/discover", client=client)
    assert st == 200 and "mcp-session-id" not in client.headers, client.headers
    # client 2 takes ITS request 3 back: client 1's sequence goes on (a label from before a
    # restart is as good as one given now)
    for mine, its in ((one, two), ("from-before-a-restart", two), (one, "")):
        odd.heard.clear()
        c1 = a.begin("run_saved", 3, client=Client(OLD, mine), line=O, item=FLASH["id"], wait_s=20)
        await until(lambda: b"erase\r" in odd.heard)
        c2 = a.begin("send_and_read", 3, client=Client(OLD, its), line=B, wait_for="never",
                     timeout_s=20)
        await until(lambda: len(a.tools.acting.calls) == 2)
        await a.cancel(3, client=Client(OLD, "nobody's"))
        await a.cancel(3, client=Client(OLD, its))
        assert await asyncio.wait_for(c2, 1) == (202, None)
        st, body = await asyncio.wait_for(c1, 5)
        assert st == 200 and odd.heard == b"erase\rwrite\r", (mine, its, body, odd.heard)
    # no session at all, and two calls that fit: neither ends; when one is left, it does
    calls = [a.begin("send_and_read", 3, line=B, wait_for="never", timeout_s=1),
             a.begin("send_and_read", 3, line=O, wait_for="never", timeout_s=20)]
    await until(lambda: len(a.tools.acting.calls) == 2)
    await a.cancel(3)
    st, body = await calls[0]
    assert st == 200 and not calls[1].done(), body
    await a.cancel(3)
    assert await asyncio.wait_for(calls[1], 1) == (202, None)
    # those that look at a job, the same
    head, _ = await a.ok("run_saved", line=B, item="aaaa000000000003", wait_s=0)
    looks = [a.begin("job_status", 5, client=Client(OLD, s), job=head["job"], wait_s=2)
             for s in (one, two)]
    await until(lambda: len(a.tools.acting._looking) == 2)
    await a.cancel(5, client=Client(OLD, two))
    assert await asyncio.wait_for(looks[1], 1) == (202, None) and not looks[0].done()
    assert (await looks[0])[0] == 200 and a.jobs()
    await a.ok("stop_job", job=head["job"])
    assert not a.tools.acting._looking and not a.tools.acting._waiting
    print("two clients with one token: a cancel ends the right call, or none  OK")


@lab()
async def test_closed_connection(a):
    """Revision 2026-07-28: a client takes its request back by closing the connection, and has no
    other way. An older one's lost connection is none of that (test_hung_up)."""
    odd, acting = a.odd, a.tools.acting
    a.state.config.console_library["shared"].append(FLASH)
    st, body = await a.rpc("server/discover")
    now = body["result"]["instructions"]
    st, body = await a.rpc("initialize", {"protocolVersion": OLD}, client=Client(OLD))
    before = body["result"]["instructions"]
    assert "that sends nothing" in now and "you get its answer" not in now, now
    assert "you get its answer" in before and "that sends nothing" not in before, before

    async def closed(name, begun, rid=1, who="rig", **args):
        """A call whose client closes the connection once begun() is true."""
        client = Client(NEW)
        call = a.begin(name, rid, who, client, **args)
        await until(begun)
        client.gone.set()
        assert await asyncio.wait_for(call, 2) == (202, None), name
    # frames that wait for their gap
    frames = [{"id": "300"}] * 20
    await closed("can_send", lambda: len(a.peer.received) >= 3, line=C, frames=frames,
                 gap_ms=100, listen_s=0)
    heard = len(a.peer.received)
    await asyncio.sleep(0.4)
    assert len(a.peer.received) <= heard + 1 < 12, (heard, len(a.peer.received))
    # a saved sequence: it doesn't get to its second step; told once, then it runs again
    run = {"line": O, "item": FLASH["id"]}
    await closed("run_saved", lambda: b"erase\r" in odd.heard, wait_s=20, **run)
    assert not a.jobs(), a.jobs()
    said = await a.no("run_saved", "nothing was sent now", "the client closed its connection",
                      "went out then: job ", ", stopped in step 2 of 3. ", wait_s=0, **run)
    assert odd.heard == b"erase\r", (said, odd.heard)
    head, _ = await a.ok("run_saved", wait_s=5, **run)
    assert head["state"] == "done" and odd.heard == b"erase\rerase\rwrite\r", (head, odd.heard)
    # a slow write; the same call before this end is seen here is told the same
    odd.heard.clear()
    slow = {"line": O, "text": "x" * 60, "char_delay_ms": 50}
    with mock.patch.object(mcp_act, "GONE_POLL_S", 5):
        client = Client(NEW)
        call = a.begin("send_and_read", 1, client=client, **slow)
        await until(lambda: len(odd.heard) >= 4)
        client.gone.set()
        await a.no("send_and_read", "nothing was sent now", " of 61 bytes. ", **slow)
        heard = len(odd.heard)
        await call
    await asyncio.sleep(0.3)
    assert len(odd.heard) == heard < 15, odd.heard
    # DTR / RTS and a BREAK are left as they should be
    port = a.state.supervisor.get_runner(BOARD).serial_instance
    a.state.config.get_mapping(BOARD).options.line_actions[0].steps = "dtr off, 3000 ms, dtr on"
    port.dtr = True
    await closed("set_lines", lambda: not port.dtr, line=B, action="Reset")
    assert port.dtr, "held in reset"
    await closed("send_break", lambda: port.break_condition, line=B, ms=2000)
    assert not port.break_condition
    # a person is asked no longer, and a yes given just then does nothing
    a.desk._lines.clear()   # (the other token's short reservation)
    await closed("send_and_read", lambda: a.desk.waiting(), who="asks", line=O, text="asked")
    assert not a.desk.waiting() and b"asked" not in odd.heard and a.desk.activity[-1].result \
        == "not_done", a.desk.activity[-1]
    # it has no notifications/cancelled: one is ignored, whatever call it names
    odd.on_line = lambda line: odd.later((1.0, "done\r\n$ "))
    await a.ok("send_and_read", line=O, key="ctrl-u", timeout_s=0.2)
    for client, sender in ((Client(NEW), Client(NEW)), (Client(NEW), Client(OLD)),
                           (Client(OLD), Client(NEW))):
        call = a.begin("send_and_read", 4, client=client, line=O, text="long", timeout_s=5)
        await until(lambda: odd.heard.endswith(b"long\r"))
        await a.cancel(4, client=sender)
        st, body = await call
        assert st == 200 and "done" in body["result"]["content"][1]["text"], body
        odd.heard.clear()
    # an answer that was ready when the connection was closed is kept for who asks again
    odd.on_line = lambda line: odd.later((0.02, "quick\r\n$ "))
    client = Client(NEW)
    with mock.patch.object(mcp_act, "GONE_POLL_S", 5):
        call = asyncio.ensure_future(a.use("send_and_read", client=client, line=O, text="last"))
        await until(lambda: odd.heard.endswith(b"last\r"))
        client.gone.set()
        await call
    head, out = await a.ok("send_and_read", line=O, text="last")
    assert "repeated" in head and "quick" in out and odd.heard.count(b"last\r") == 1, head
    # a job somebody looks at goes on
    head, _ = await a.ok("run_saved", line=B, item="aaaa000000000003", wait_s=0)
    client = Client(NEW)
    call = a.begin("job_status", 6, client=client, job=head["job"], wait_s=20)
    await until(lambda: acting._looking)
    client.gone.set()
    await asyncio.wait_for(call, 2)
    assert a.jobs() and not acting._looking and not acting._waiting
    await a.ok("stop_job", job=head["job"])
    print("2026-07-28: a closed connection ends its call, and nothing else does  OK")


@lab()
async def test_half_command(a):
    """What a cut write leaves at the prompt: the next one there is told, once."""
    odd, runner = a.odd, a.state.supervisor.get_runner(ODD)
    a.state.config.console_library["shared"].append(FLASH)

    async def cut(text="setenv bootcmd run_test", rid=1):
        """A slow write its client takes back after "setenv b"."""
        odd.heard.clear()
        a.tools.acting.acts.clear()   # (one that was cut before is no concern of this one)
        call = a.begin("send_and_read", rid, line=O, text=text, char_delay_ms=40)
        await until(lambda: len(odd.heard) >= 8)
        await a.cancel(rid)
        assert await asyncio.wait_for(call, 1) == (202, None)
        a.desk._lines.clear()   # (its short reservation)
        return bytes(odd.heard)
    half = await cut()
    # refused once, with what stands there and how to clear it; then it is the caller's to say
    said = await a.no("send_and_read", "unfinished: nothing was sent", f"({half.decode()})",
                      f"{len(half)} bytes", "ctrl-c or ctrl-u", "a line break would run them",
                      line=O, text="version")
    assert odd.heard == half, (said, odd.heard)
    await a.ok("send_and_read", line=O, text="version", timeout_s=0.3)
    assert odd.heard == half + b"version\r", odd.heard
    # the call that was cut, made again, is told both at once
    half = await cut()
    text = "setenv bootcmd run_test"
    await a.no("send_and_read", "nothing was sent now", f"({half.decode()})",
               "the same call once more", line=O, text=text, char_delay_ms=40)
    assert odd.heard == half
    await a.ok("send_and_read", line=O, text=text, char_delay_ms=1, timeout_s=0.3)
    assert odd.heard == half + text.encode() + b"\r", odd.heard
    # what clears it goes out at once, and it is over
    for n, clears in enumerate(({"key": "ctrl-c"}, {"key": "ctrl-u"}, {"text": ""},
                                {"hex": "03 41 0d"}, {"text": "\nversion", "line_ending": "lf"})):
        half = await cut(rid=10 + n)
        a.tools.acting.acts.clear()
        await a.ok("send_and_read", line=O, timeout_s=0.2, **clears)
        await a.ok("send_and_read", line=O, text="version", timeout_s=0.2)
        assert odd.heard.endswith(b"version\r"), (clears, odd.heard)
    # what was whole, or ended a line, leaves nothing: "one" CR "tw"
    odd.heard.clear()
    await cut("abcdefg\r")
    await a.ok("send_and_read", line=O, text="version", timeout_s=0.2)
    # another token is not told the text (it may be a password), a saved run is refused as well
    half = await cut(rid=20)
    said = await a.no("run_saved", "unfinished: nothing was sent", "sent by somebody else",
                      who="second", line=O, item=FLASH["id"])
    assert half.decode() not in said and odd.heard == half and not a.jobs(), said
    # nobody is asked about a call that is refused for this
    half = await cut(rid=21)
    await a.no("send_and_read", "unfinished: ", who="asks", line=O, text="version")
    half = await cut(rid=23)
    await a.no("run_saved", "unfinished: ", who="asks", line=O, item=FLASH["id"])
    assert not a.desk.waiting() and odd.heard == half
    # a line that is not the call's anyway: that is said, and this kept for later
    half = await cut(rid=22)
    await a.desk.keep_off(O, 1, "op")
    await a.no("send_and_read", "kept_off", line=O, text="version")
    await a.desk.let_on(O, "op")
    await a.no("send_and_read", "unfinished: ", line=O, text="version")
    # forgotten: somebody wrote, a reset, another device, ten minutes
    look = a.desk.unfinished
    for n, how in enumerate(("write", "reset", "port", "time")):
        await cut(rid=30 + n)
        assert look._stands(O, look._lines[O]), how
        if how == "write":
            await runner.serial_write(b"x", "client 10.0.0.5:51234")
            assert not look.look(O, "x"), how
            runner.inputs.clear()
        elif how == "reset":
            await a.ok("set_lines", line=O, pulse="dtr", pulse_ms=20, timeout_s=0)
        elif how == "port":
            serial = a.state.config.get_mapping(ODD).serial
            serial.port = "/dev/else"
            assert not look.look(O, "x"), how
            serial.port = "/dev/odd"
        else:
            kept, runner.lines_moved = look._lines[O], 0.0
            runner.inputs.clear()
            look._lines[O] = dataclasses.replace(kept, at=kept.at - 590)
            assert look._stands(O, look._lines[O])
            look._lines[O] = dataclasses.replace(kept, at=kept.at - 601)
        await a.ok("send_and_read", line=O, text="version", timeout_s=0.2)
    # a saved sequence that is stopped in the middle of a line
    odd.echoes = False
    a.state.config.console_library["shared"].append(
        {"id": "aaaa0000000000fe", "kind": "sequence", "name": "Echoed", "echo": True,
         "steps": [{"type": "send", "text": "setenv c"}]})
    head, _ = await a.ok("run_saved", line=O, item="aaaa0000000000fe", wait_s=0)
    await until(lambda: odd.heard.endswith(b"setenv c"))
    await a.ok("stop_job", job=head["job"])
    await a.no("send_and_read", "8 bytes of a command", "(setenv c)", line=O, text="version")
    print("half a command at the prompt: told once to who sends next, or cleared  OK")


@lab()
async def test_long_write(a):
    """What takes long on the line goes out in pieces, each after a look; nobody's bytes are
    lost for it."""
    odd, runner = a.odd, a.state.supervisor.get_runner(ODD)
    odd.echoes = False
    a.state.config.get_mapping(ODD).serial.baudrate = 9600
    runner.serial_instance.baudrate = 9600   # (1.04 ms a byte)
    parts, real = [], runner.serial_write

    async def write(data, *args, **kw):
        parts.append((time.monotonic(), len(data), runner.writer_hold is not None))
        return await real(data, *args, **kw)
    with mock.patch.object(runner, "serial_write", write):
        # 1201 bytes: 1.25 s
        head, _ = await a.ok("send_and_read", line=O, text="y" * 1200, timeout_s=0.2)
        assert head["sent"] == "1201 bytes" and odd.heard == b"y" * 1200 + b"\r", head
        sizes, times = [n for _t, n, _h in parts], [t for t, _n, _h in parts]
        assert len(parts) == 7 and max(sizes) == 192, sizes
        assert 0.9 < times[-1] - times[0] < 1.6 and not any(h for _t, _n, h in parts), parts
        # a short one: at once, with the port held
        parts.clear()
        await a.ok("send_and_read", line=O, text="y" * 100, timeout_s=0.2)
        assert [(n, h) for _t, n, h in parts] == [(101, True)], parts
        # the reply too
        parts.clear()
        call = asyncio.ensure_future(a.ok("send_and_read", line=O, reply_when="Hit",
                                          reply="z" * 200, timeout_s=5, wait_for="never"))
        await asyncio.sleep(0.2)
        odd.say(b"Hit\r\n")
        await until(lambda: odd.heard.endswith(b"z" * 200))
        assert [h for _t, _n, h in parts] == [False, False], parts
        await a.desk.pause("admin")
        await a.desk.resume("admin")
        with contextlib.suppress(AssertionError):
            await call
    # a person comes: it stops there, and says how much went
    for how in ("person", "cancel", "client"):
        odd.heard.clear()
        call = a.begin("send_and_read", 7, line=O, text="z" * 4000, timeout_s=5)
        await until(lambda: len(odd.heard) > 300)
        if how == "person":
            a.desk.person_acted(O, "op", "typed in the console")
        elif how == "cancel":
            await a.cancel(7)
        else:
            await runner.serial_write(b"!", "client 10.0.0.5:51234")
        st, body = await asyncio.wait_for(call, 1)
        await asyncio.sleep(0.4)
        heard = odd.heard.count(b"z")
        assert 300 < heard < 1200, (how, heard)
        if how != "cancel":
            assert f"went out before: {heard} of 4001 bytes" in body["result"]["content"][0][
                "text"], (how, heard, body)
        else:
            await a.no("send_and_read", f"went out then: {heard} of 4001 bytes", line=O,
                       text="z" * 4000, timeout_s=5)
        a.desk._acted.clear()
        a.desk._lines.clear()
        runner.inputs.clear()
        a.desk.unfinished._lines.clear()
    # a port that stops sending (flow control)
    held = [0]
    with mock.patch.object(runner, "port_sent", lambda: runner.status.bytes_out - held[0]), \
            mock.patch.object(mcp_act, "HOLD_WAIT_S", 0.3):
        call = asyncio.ensure_future(a.no("send_and_read", "doesn't send (flow control?)",
                                          "went out before: ", " of 4001 bytes", line=O,
                                          text="z" * 4000, timeout_s=5))
        await asyncio.sleep(0.3)
        held[0] = 500
        await asyncio.wait_for(call, 2)
    print("a long write: in pieces, stopped between two of them  OK")


@lab()
async def test_told_truly(a):
    """What a call that ends early says of what went out, and what the audit log keeps of it."""
    odd = a.odd
    # a BREAK is as long as it was
    call = asyncio.ensure_future(a.no("send_break", "taken_over: the call was ended", line=B,
                                      ms=2000))
    port = a.state.supervisor.get_runner(BOARD).serial_instance
    await until(lambda: port.break_condition)
    await asyncio.sleep(0.3)
    a.desk.person_acted(B, "op", "typed in the console")
    said = await call
    got = re.search(r"went out before: a BREAK of (\d+) ms instead of 2000\. ", said)
    assert got and 250 < int(got[1]) < 1000, said
    [note] = a.audited("assistant_control")
    assert note.endswith(f": a BREAK of {got[1]} ms instead of 2000 went out"), note
    a.desk._acted.clear()
    # a pattern on DTR / RTS that was cut
    a.state.config.get_mapping(BOARD).options.line_actions[0].steps = "dtr off, 3000 ms, dtr on"
    call = asyncio.ensure_future(a.no("set_lines", "DTR / RTS: Reset (cut short). ", line=B,
                                      action="Reset"))
    await until(lambda: any(c.sent for c in a.tools.acting.calls))
    a.desk.person_acted(B, "op", "typed in the console")
    await call
    a.desk._acted.clear()
    # a job that was stopped with the call
    a.state.config.console_library["shared"].append(FLASH)
    call = asyncio.ensure_future(a.no("run_saved", "paused: the call was ended", line=O,
                                      item=FLASH["id"], wait_s=20))
    await until(lambda: b"erase\r" in odd.heard)
    await a.desk.pause("admin")
    said = await call
    assert re.search(r"went out before: job [0-9a-f]+, stopped in step 2 of 3\. ", said), said
    await a.desk.resume("admin")
    call = asyncio.ensure_future(a.no("run_saved", "taken_over: the call was ended", line=B,
                                      item="aaaa000000000003", wait_s=20))
    await until(lambda: a.jobs())
    a.desk.person_acted(B, "op", "typed in the console")
    said = await call
    assert re.search(r"went out before: job [0-9a-f]+, stopped\. ", said) and not a.jobs(), said
    a.desk._acted.clear()
    # a Modbus device that is slower than the desk waits: its request went out all the same
    points = a.state.config.get_mapping(GW).modbus_poll.points
    points.append(dataclasses.replace(points[0], name="dead", unit=9, address=3))
    a.state.supervisor.get_runner(GW)._resp_timeout = 3.0
    for how in ("person", "cancel"):
        a.slave.heard.clear()
        a.desk.activity.clear()
        call = a.begin("modbus_read", 5, line=G, now=True, points=["dead", "speed"])
        await until(lambda: len(a.slave.heard) >= 8)
        if how == "person":
            a.desk.person_acted(G, "op", "wrote a point")
        else:
            await a.cancel(5)
        st, body = await asyncio.wait_for(call, 2.9)
        if how == "person":
            text = body["result"]["content"][0]["text"]
            assert text.startswith("taken_over: the call was ended. This went out before: the "
                                   "Modbus requests for 1 of 2 points. "), text
        await asyncio.sleep(3.0)
        assert len(a.slave.heard) == 8, a.slave.heard
        [note] = [x for x in a.desk.activity if "Modbus" in x.what]
        assert note.what.endswith(": the Modbus requests for 1 of 2 points went out") \
            and (note.result, note.count) == ("done", 1), note
        a.desk._acted.clear()
        a.tools.acting.calls.clear()
        a.tools.acting.acts.clear()
    # ser2netweb stops: "again" only where nothing went out
    odd.on_line = lambda line: None
    calls = [asyncio.ensure_future(a.no("send_and_read", *said, **args)) for said, args in (
        (("paused: the call was ended", "before: 5 bytes. ser2netweb is stopping. Look at the "
          "device's output first"), {"line": O, "text": "long", "timeout_s": 20}),
        (("paused: nothing was done. ser2netweb is stopping. Possible again in 60 s.",),
         {"line": B, "wait_for": "never", "timeout_s": 20}))]
    await until(lambda: odd.heard.endswith(b"long\r"))
    a.desk.close()
    sent, _nothing = await asyncio.wait_for(asyncio.gather(*calls), 1)
    assert "again in" not in sent and "try again" not in sent, sent
    a.desk.open()
    print("a call that ends early says what went out, and so does the audit log  OK")


@lab()
async def test_frames_again(a):
    """The answer to 64 frames whose connection was lost needs no room for 64 more; a cancel needs
    none in the token's budget of calls."""
    frames = [{"id": "300"}] * 64
    client = Client(OLD)
    call = asyncio.ensure_future(a.use("can_send", client=client, line=C, frames=frames,
                                       listen_s=1))
    await until(lambda: len(a.peer.received) >= 64)
    client.gone.set()
    await call
    head, _ = await a.ok("can_send", line=C, frames=frames, listen_s=1)
    assert "repeated" in head and head["sent"] == 64 and len(a.peer.received) == 64, head
    # the budget is used up: a call is refused, its cancel is not
    a.peer.received.clear()
    await asyncio.sleep(0.3)
    call = a.begin("can_send", 5, line=C, frames=frames[:20], gap_ms=100, listen_s=0)
    await until(lambda: len(a.peer.received) >= 3)
    a.refills = False
    a.tools.budget._left["device 0000000000000001"] = (0.0, time.monotonic() + 60)
    st, body = await a.rpc("tools/list")
    assert st == 429, (st, body)
    for batch in ({"jsonrpc": "2.0", "method": "notifications/initialized"},
                  {"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": 5, "reason": "x" * 5000}},
                  [{"jsonrpc": "2.0", "method": "notifications/cancelled",
                    "params": {"requestId": 5}}]):
        assert (await a.rpc("", batch=batch))[0] == 429 and not call.done(), batch
    await a.cancel(5)
    assert await asyncio.wait_for(call, 1) == (202, None)
    heard = len(a.peer.received)
    await asyncio.sleep(0.4)
    assert len(a.peer.received) <= heard + 1 < 15, (heard, len(a.peer.received))
    print("a lost answer to 64 frames, and a cancel with no budget left  OK")


# ---------------------------------------------------------------- a person
@lab()
async def test_asked(a):
    """Rights that ask: one question for one action, whatever is called again."""
    rig = {"who": "asks", "line": B}
    with mock.patch.object(mcp_act, "WAIT_MAX_S", 0.4):
        said = await a.no("send_and_read", "NOT DONE YET", "left", text="version", **rig)
        assert "Exactly the same call" in said, said
        [ask] = a.desk.waiting()
        assert (ask.action.data, ask.action.what) == (
            b"version\r", "send 8 bytes and read the answer"), ask.action
        await a.no("send_and_read", "NOT DONE YET", text="version", **rig)
        assert [x.id for x in a.desk.waiting()] == [ask.id] and not a.board.heard
        a.desk.answer(ask.id, "once", "admin")
        head, out = await a.ok("send_and_read", text="version", timeout_s=5, **rig)
        assert "U-Boot" in out and bytes(a.board.heard) == b"version\r", (out, a.board.heard)
        await a.no("send_and_read", "NOT DONE YET", text="version", **rig)   # (once was once)
        a.desk.answer(a.desk.waiting()[0].id, "no", "admin")
        await a.no("send_and_read", "denied: nothing was done", text="version", **rig)
        # a call that needs two rights asks once, for all it does; one yes is one to all of it
        act = {"action": "Reset", "reply_when": "Hit any key", "reply": "hunter2",
               "wait_for": "=> ", "timeout_s": 20}
        await a.no("set_lines", "NOT DONE YET", **act, **rig)
        [ask] = a.desk.waiting()
        assert (ask.right, ask.action.also, ask.action.data) == ("control", ("send",), b"hunter2")
        assert ask.action.what == ("switch DTR / RTS: Reset, then send 7 bytes when it prints "
                                   "“Hit any key”"), ask.action
        assert "it gets: hunter2" in ask.action.detail and "dtr off" in ask.action.detail
        a.desk.answer(ask.id, "once", "admin")
        boots = a.board.boots
        head, _ = await a.ok("set_lines", **act, **rig)
        assert a.board.boots == boots + 1 and a.board.state == "prompt", head
        assert not a.desk.waiting(), a.desk.waiting()
        # ... each part of it is recorded under the right it used, when it was done
        [[reset], [sent]] = a.audited("assistant_control"), a.audited("assistant_send")[-1:]
        assert reset.endswith(": DTR / RTS: Reset went out"), reset
        assert ask.action.what in sent and sent.endswith(": 7 bytes went out"), sent
        # ... (once was once), and so is a no; a BREAK with a reply asks once too
        await a.no("set_lines", "NOT DONE YET", **act, **rig)
        a.desk.answer(a.desk.waiting()[0].id, "no", "admin")
        await a.no("set_lines", "denied", **act, **rig)
        await a.no("send_break", "NOT DONE YET", reply_when="Hit", reply=" ", **rig)
        [ask] = a.desk.waiting()
        assert ask.action.what.endswith("then send 1 byte when it prints “Hit”"), ask.action
        a.desk.token_changed(ask.token_id)
        a.board.line = ""   # (the rest of the reply was typed at the prompt)
        # what a saved sequence sends is shown; one that was edited meanwhile is asked again
        await a.no("run_saved", "NOT DONE YET", item="aaaa000000000002",
                   params={"value": "5"}, **rig)
        [ask] = a.desk.waiting()
        for part in ('value = "5"', '1. send "setenv x 5" CR', 'for "x=5"'):
            assert part in ask.action.detail, ask.action.detail
        a.desk.answer(ask.id, "once", "admin")
        steps = a.state.config.console_library["shared"][1]["steps"]
        steps[0] = {"type": "send", "text": "setenv y {value}"}
        await a.no("run_saved", "NOT DONE YET", item="aaaa000000000002",
                   params={"value": "5"}, **rig)
        steps += [{"type": "send", "text": f"echo {i} {'x' * 90}"} for i in range(60)]
        await a.no("run_saved", "NOT DONE YET", item="aaaa000000000002",
                   params={"value": "6"}, **rig)
        assert re.search(r"… and \d+ more steps$", a.desk.waiting()[-1].action.detail)
    # the answer comes while the call waits
    a.desk._lines.clear()
    call = asyncio.ensure_future(a.ok("send_and_read", text="version", **rig))
    await until(lambda: a.desk.waiting())
    a.desk.answer(a.desk.waiting()[0].id, "15min", "admin")
    head, out = await call
    assert "U-Boot" in out, head
    await a.ok("send_and_read", text="printenv bootdelay", **rig)   # (15 minutes: not asked)
    # 15 minutes for the resets are none for what is typed: that is asked for, by its own name
    a.desk._lines.clear()
    act = {"action": "Reset", "reply_when": "Hit any key", "reply": " ", "wait_for": "=> ",
           "timeout_s": 20}
    call = asyncio.ensure_future(a.ok("set_lines", **act, **rig))
    await until(lambda: a.desk.waiting())
    a.desk.answer(a.desk.waiting()[0].id, "15min", "admin")
    await call
    with mock.patch.object(mcp_act, "WAIT_MAX_S", 0.4):
        await a.no("send_and_read", "NOT DONE YET", text="version", **rig)
        assert [x.right for x in a.desk.waiting()] == ["send"], a.desk.waiting()
        a.desk.answer(a.desk.waiting()[0].id, "no", "admin")
        await a.no("set_lines", "NOT DONE YET", **act, **rig)
        assert [x.right for x in a.desk.waiting()] == ["send"], a.desk.waiting()
    await a.ok("set_lines", action="Reset", timeout_s=1, **rig)
    print("a person is asked once for one action, sees what it does, and what they said holds  OK")


@lab()
async def test_person_wins(a):
    odd = a.odd
    odd.on_line = lambda line: odd.later((3.0, "done\r\n$ "))
    call = asyncio.ensure_future(a.no(
        "send_and_read", "taken_over: the call was ended", "went out before: 5 bytes",
        "op works on this line", line=O, text="long", timeout_s=20))
    await until(lambda: odd.heard.endswith(b"long\r"))
    a.desk.person_acted(O, "op", "typed in the console")
    began = time.monotonic()
    await call
    assert time.monotonic() - began < 1, "it is told at once"
    await a.no("send_and_read", "taken_over: nothing was done", "op works on this line",
               line=O, text="more")
    head, _ = await a.ok("list_lines", name_contains="Odd")
    assert 50 < head["lines"][0]["a_person_works_here_for_s"] <= 61, head
    # ... while the call waited for the port: the last look before the bytes sees it
    a.desk._acted.clear()
    heard = len(odd.heard)
    free = asyncio.Event()
    with mock.patch.object(a.state.supervisor.get_runner(ODD), "deferred_done", free.wait):
        call = asyncio.ensure_future(a.use("send_and_read", line=O, text="late"))
        await until(lambda: a.desk.reservation(O) is not None)
        a.desk.person_acted(O, "op", "typed in the console")
        free.set()
        head, _ = await call
    assert head.startswith("taken_over: nothing was done. op works on this line"), head
    assert len(odd.heard) == heard, odd.heard
    # ... in the middle of what goes out a character at a time
    a.board.heard.clear()
    call = asyncio.ensure_future(a.use("send_and_read", line=B, text="x" * 60, char_delay_ms=50))
    await until(lambda: len(a.board.heard) > 3)
    a.desk.person_acted(B, "op", "typed in the console")
    head, _ = await call
    assert re.match(r"taken_over: .* went out before: \d+ of 61 bytes\. op works", head), head
    assert len(a.board.heard) < 15, a.board.heard
    # kept off, and let on again
    a.desk._acted.clear()
    await a.desk.keep_off(B, 1, "op")
    await a.no("send_and_read", "kept_off", "tell the person", line=B, text="x")
    head, _ = await a.ok("line_status", line=B)
    assert head["kept_off_until"].startswith("20") and head["line_actions"] == ["Reset"], head
    assert await a.desk.let_on(B, "op")
    await a.ok("send_and_read", line=B, key="ctrl-u", timeout_s=0.2)   # (x... at the prompt)
    # another client writes to the board; the assistant's own bytes are not another client's
    runner = a.state.supervisor.get_runner(BOARD)
    _r, w = await asyncio.open_connection("127.0.0.1", a.state.config.get_mapping(
        BOARD).network.port)
    await a.ok("send_and_read", line=B, text="version")
    w.write(b"\r")
    await until(lambda: any("assistant" not in k for k in runner.inputs))
    await a.no("send_and_read", "in_use", "Possible again in", line=B, text="version")
    w.close()
    runner.inputs.clear()
    # paused: a call that waits ends, the next one doesn't get in
    odd.on_line, a.desk._acted = (lambda line: odd.later((3.0, "x"))), {}
    call = asyncio.ensure_future(a.no(
        "send_and_read", "paused: the call was ended", "went out before: 6 bytes",
        "paused all assistants", line=O, text="again", timeout_s=20))
    listening = asyncio.ensure_future(a.no("send_and_read", "paused: nothing was done", line=B,
                                           wait_for="never", timeout_s=20))
    await until(lambda: odd.heard.endswith(b"again\r"))
    await a.desk.pause("admin")
    await asyncio.wait_for(asyncio.gather(call, listening), 1)
    await a.no("list_lines", "paused: a person paused all device tokens", "Nothing was read")
    await a.desk.resume("admin")
    print("a person who types ends the assistant's turn; kept off, in use, paused  OK")


@lab()
async def test_turn_ends(a):
    """Whatever ends the token's turn on a line ends what it does there at once, in the middle
    of it too; the answer says what went out before, and none of the device's output after."""
    # frames that wait for their gap: a pause, a person, the token revoked
    frames = [{"id": f"{0x300 + i:x}"} for i in range(20)]
    tokens = a.state.config.device_tokens
    [rig] = [t for t in tokens if t.name == "rig"]
    for code in ("paused", "taken_over", "revoked"):
        a.peer.received.clear()
        call = a.begin("can_send", 1, line=C, frames=frames, gap_ms=100, listen_s=5)
        await until(lambda: len(a.peer.received) >= 3)
        if code == "paused":
            await a.desk.pause("admin")
        elif code == "taken_over":
            a.desk.person_acted(C, "op", "sent a frame")
        else:
            a.state.config.device_tokens = [t for t in tokens if t is not rig]
            a.desk.token_changed(rig.id)
        heard = len(a.peer.received)
        [said] = (await asyncio.wait_for(call, 1))[1]["result"]["content"]
        await asyncio.sleep(0.4)
        assert len(a.peer.received) <= heard + 1, (code, heard, len(a.peer.received))
        got = re.match(code + r": the call was ended\. This went out before: (\d+) of 20 frames"
                       r"( \(1 more may have\))?\. ", said["text"])
        assert got and int(got[1]) + bool(got[2]) >= len(a.peer.received) >= int(got[1]), (
            said, len(a.peer.received))
        [note] = [x for x in a.desk.activity if x.line == C and x.result == "done"][-1:]
        assert f"{got[1]} of 20 frames went out (" in note.what, note
        await a.desk.resume("admin")
        a.desk._acted.clear()
        a.state.config.device_tokens = tokens
    # between a BREAK and its SysRq key
    a.board.heard.clear()
    with mock.patch.object(mcp_act, "SYSRQ_PAUSE_S", 0.5):
        call = asyncio.ensure_future(a.no(
            "send_break", "taken_over: the call was ended", "went out before: a BREAK of 60 ms.",
            line=B, ms=60, sysrq="b"))
        await until(lambda: any(x.noted for x in a.tools.acting.calls))
        a.desk.person_acted(B, "op", "typed in the console")
        await asyncio.wait_for(call, 0.4)
        await asyncio.sleep(0.5)
    assert not a.board.heard, a.board.heard
    a.desk._acted.clear()
    # the last look and the write are one step, also where a write is a task of its own (Python
    # 3.10 and 3.11): a person who comes between the two is seen
    real, seen = mcp_act.asyncwait.wait_for, []

    async def late(aw, timeout):
        if getattr(aw, "__qualname__", "") == "Pieces.send.<locals>.one":
            seen.append(aw)
            a.desk.person_acted(B, "op", "typed in the console")
        return await real(aw, timeout)
    with mock.patch.object(mcp_act.asyncwait, "wait_for", late):
        await a.no("send_and_read", "taken_over: nothing was done", line=B, text="late")
    assert seen and not a.board.heard, a.board.heard
    a.desk._acted.clear()
    # points read one after another
    base = a.state.config.get_mapping(GW).modbus_poll.points
    base += [dataclasses.replace(base[1], name=f"p{i}", address=20 + i) for i in range(20)]
    a.slave.heard.clear()
    gateway = a.state.supervisor.get_runner(GW)
    on_the_bus = gateway._on_the_bus

    async def slowly(*args):
        await asyncio.sleep(0.05)
        return await on_the_bus(*args)
    with mock.patch.object(gateway, "_on_the_bus", slowly):
        call = asyncio.ensure_future(a.no("modbus_read", "taken_over: the call was ended",
                                          "Modbus requests for", "of 22 points", line=G, now=True))
        await until(lambda: len(a.slave.heard) >= 3 * 8)
        a.desk.person_acted(G, "op", "wrote a point")
        await asyncio.wait_for(call, 1)
    heard = len(a.slave.heard)
    await asyncio.sleep(0.4)
    assert len(a.slave.heard) == heard < 8 * 8, (heard, len(a.slave.heard))
    # a token that may no longer read the line hears nothing more of it
    call = asyncio.ensure_future(a.no("send_and_read", "no_right", line=B, wait_for="never",
                                      timeout_s=20))
    await until(lambda: a.tools.acting.calls)
    a.state.config.device_tokens = [
        dataclasses.replace(t, lines=(O,)) if t is rig else t for t in tokens]
    a.desk.token_changed(rig.id)
    await asyncio.wait_for(call, 1)
    a.state.config.device_tokens = tokens
    # one that was only changed may look again and go on: nothing says to stop
    call = asyncio.ensure_future(a.no("send_and_read", "revoked: the call was ended",
                                      "then ask again", line=O, text="slow", timeout_s=20))
    await until(lambda: a.odd.heard.endswith(b"slow\r"))
    a.desk.token_changed(rig.id)
    assert "tell the person" not in await asyncio.wait_for(call, 1)
    # ser2netweb stops: every call says so at once
    a.odd.on_line = lambda line: None
    calls = [asyncio.ensure_future(a.no("send_and_read", "paused: ", "is stopping", **args))
             for args in ({"line": O, "text": "long", "timeout_s": 20},
                          {"line": B, "wait_for": "never", "timeout_s": 20})]
    await until(lambda: a.odd.heard.endswith(b"long\r"))
    a.desk.close()
    await asyncio.wait_for(asyncio.gather(*calls), 1)
    a.desk.open()
    print("the turn ends: frames, a SysRq key, points, a listener stop in the middle  OK")


@lab()
async def test_other_device(a):
    """The line is connected to something else after a person said yes, or while the call waits
    for the port: nothing goes to the new device."""
    boots = a.board.boots

    async def other(call):
        async with a.state.edit_config():
            m = a.state.config.get_mapping(BOARD)
            m.serial.port = "/dev/new" if m.serial.port == "/dev/board" else "/dev/board"
        head = (await asyncio.wait_for(call, 2))[0]
        assert head.startswith("changed: nothing was done."), head
    for name, args in (("send_and_read", {"text": "erase all"}), ("send_break", {"sysrq": "b"}),
                       ("set_lines", {"action": "Reset"})):
        call = asyncio.ensure_future(a.use(name, "asks", line=B, **args))
        await until(lambda: a.desk.waiting())
        await other(call)
        assert not a.desk.waiting(), name
    free, runner = asyncio.Event(), a.state.supervisor.get_runner(BOARD)
    for name, args in (("send_and_read", {"text": "x"}), ("send_break", {}),
                       ("send_and_read", {"text": "x", "char_delay_ms": 5})):
        with mock.patch.object(runner, "deferred_done", free.wait):
            call = asyncio.ensure_future(a.use(name, line=B, **args))
            await until(lambda: a.desk.reservation(B) is not None)
            await other(call)
    assert not a.board.heard and a.board.boots == boots, a.board.heard
    print("a line that became another device: what was approved doesn't go there  OK")


@lab()
async def test_others_write(a):
    """Another client writes in the middle: its bytes arrive, and the call stops."""
    odd, runner = a.odd, a.state.supervisor.get_runner(ODD)
    odd.echoes = False
    port = a.state.config.get_mapping(ODD).network.port
    _r, w = await asyncio.open_connection("127.0.0.1", port)
    # between the characters of a slow write
    call = asyncio.ensure_future(a.use("send_and_read", line=O, text="x" * 60, char_delay_ms=50))
    await until(lambda: len(odd.heard) >= 4)
    w.write(b"STOP")
    head, _ = await asyncio.wait_for(call, 2)
    assert b"STOP" in odd.heard, odd.heard
    count = odd.heard.count(b"x")
    assert head == (f"in_use: the call was ended. This went out before: {count} of 61 bytes. "
                    "Another client wrote to this line meanwhile. Look at the line's latest "
                    "output before you go on."), head
    await asyncio.sleep(0.3)
    assert odd.heard.count(b"x") == count < 20, odd.heard
    # (what stands at the prompt is no longer the cut command alone: nothing is said of it)
    assert O in a.desk.unfinished._lines and not a.desk.unfinished.look(O, "")
    # before the reply
    runner.inputs.clear()
    odd.heard.clear()
    call = asyncio.ensure_future(a.ok("send_and_read", line=O, text="boot", reply_when="Hit",
                                      reply="stop", timeout_s=20))
    await until(lambda: odd.heard == b"boot\r")
    w.write(b"mine")
    await until(lambda: odd.heard.endswith(b"mine"))
    odd.say(b"Hit any key\r\n")
    head, out = await asyncio.wait_for(call, 2)
    assert (head["ended"], head["reply_sent"], head["sent"]) == ("in_use", False, "5 bytes"), head
    assert head["hint"].startswith("Another client wrote to this line meanwhile, so reply was "
                                   "not sent. ") and "Hit" in out and odd.heard.endswith(b"mine")
    w.close()
    # what else the desk finds on the line is told in its own words
    runner.inputs.clear()
    said = Refused("in_use", "The sequence “Flash” of op runs on this line.")
    call = asyncio.ensure_future(a.ok("send_and_read", line=O, text="boot", reply_when="Hit",
                                      reply="stop", timeout_s=20))
    await until(lambda: odd.heard.endswith(b"boot\r"))
    with mock.patch.object(a.desk, "in_use", lambda *args: said):
        odd.say(b"Hit any key\r\n")
        head, _out = await asyncio.wait_for(call, 2)
        assert head["hint"].startswith(said.text[:-1] + ", so reply was not sent. "), head
    call = a.begin("send_and_read", 5, line=O, text="x" * 60, char_delay_ms=50)
    await until(lambda: odd.heard.count(b"x") > count + 2)
    with mock.patch.object(a.desk, "in_use", lambda *args: said):
        st, body = await asyncio.wait_for(call, 1)
    assert f" of 61 bytes. {said.text} Look at the line's latest output" in \
        body["result"]["content"][0]["text"], body
    print("another client writes in between: its bytes arrive, the assistant stops  OK")


@lab()
async def test_one_call_ends(a):
    """The wait for a person, a slow write and the reading share the time of one call."""
    odd = a.odd
    odd.on_line = lambda line: odd.later((0.05, "still at it"))
    with mock.patch.object(mcp_act, "CALL_MAX_S", 4), \
            mock.patch.object(mcp_act, "AFTER_WAIT_S", 0.5):
        # (its write takes 2 s: a person has 1.5 s to answer)
        slow, began = {"line": O, "text": "x" * 41, "char_delay_ms": 50}, time.monotonic()
        await a.no("send_and_read", "NOT DONE YET", who="asks", timeout_s=1, **slow)
        assert 1.2 < time.monotonic() - began < 2, time.monotonic() - began
        began = time.monotonic()
        call = asyncio.ensure_future(a.ok("send_and_read", "asks", timeout_s=1.9, quiet_ms=5000,
                                          **slow))
        await asyncio.sleep(1)
        a.desk.answer(a.desk.waiting()[0].id, "once", "admin")
        head, _ = await call
        assert 3.5 < time.monotonic() - began < 4.5, time.monotonic() - began
        assert head["ended"] == "timeout" and "less than timeout_s" in head["hint"], head
        await a.no("send_and_read", "a timeout_s of at most 1", timeout_s=3, **slow)
        # (frames with 2 s of gaps, answered just in time: all of them go out)
        call = asyncio.ensure_future(a.ok("can_send", "asks", line=C, listen_s=0.5, gap_ms=400,
                                          frames=[{"id": "300"}] * 6))
        await asyncio.sleep(0.8)
        a.desk.answer(a.desk.waiting()[0].id, "once", "admin")
        assert (await call)[0]["sent"] == 6, call
        began = time.monotonic()
        await a.no("can_send", "NOT DONE YET", who="asks", line=C, listen_s=0.5, gap_ms=400,
                   frames=[{"id": "301"}] * 6)
        assert time.monotonic() - began < 1.5, time.monotonic() - began
    print("one call: waiting, sending and reading within its time  OK")


@lab()
async def test_paused(a):
    """A paused token: the client works as ever, every call is refused in words, and nothing is
    read or done."""
    async def listed():
        return [t["name"] for t in (await a.rpc("tools/list"))[1]["result"]["tools"]]
    tools, (_st, was) = await listed(), await a.rpc("server/discover")
    assert "send_and_read" in tools and "read_output" in tools, tools
    [token] = [t for t in a.state.config.device_tokens if t.name == "rig"]
    asked, a.board.heard[:] = len(a.desk.activity), b""

    async def refused(why):
        assert await listed() == tools, "a client keeps the list"
        st, now = await a.rpc("server/discover")
        assert st == 200 and now["result"]["instructions"] == was["result"]["instructions"], now
        for name, args in (("list_lines", {}), ("server_status", {}), ("line_status", {"line": B}),
                           ("read_output", {"line": B}), ("reserve_line", {"line": B}),
                           ("send_and_read", {"line": B, "text": "x"}),
                           ("set_lines", {"line": B, "action": "Reset"}),
                           ("can_send", {"line": C, "frames": [{"id": "1"}]}),
                           ("read_output", {"line": "no such line"}), ("send_and_read", {})):
            said = await a.no(name, f"paused: {why}. Nothing was read or done",
                              "tell the person", **args)
            assert "Board" not in said and B not in said, said
        batch = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": "send_and_read", "arguments": {"line": B, "text": "x"}}} for i in (1, 2)]
        st, answers = await a.rpc("", batch=batch)
        assert st == 200 and all(x["result"]["isError"] and "paused" in x["result"]["content"][0][
            "text"] for x in answers), answers
        assert not a.board.heard and len(a.desk.activity) == asked + 1, a.desk.activity
    await a.desk.pause("admin")
    await refused("a person paused all device tokens")
    await a.desk.resume("admin")
    asked += 1
    token.paused = True
    a.desk.token_changed(token.id)
    await refused("a person paused this device token")
    token.paused = False
    assert (await a.ok("list_lines"))[0]["total"]
    print("a paused token: refused in words, the tools still listed, nothing read or done  OK")


# ---------------------------------------------------------------- saved commands
@lab()
async def test_saved(a):
    head, _ = await a.ok("list_saved", line=B)
    got = {i["item"]: i for i in head["saved"]}
    assert list(got) == ["aaaa000000000001", "aaaa000000000002", "aaaa000000000003"], head
    assert got["aaaa000000000002"]["params"] == [{"name": "value", "label": "Value",
                                                  "kind": "text", "needed": True}], head
    assert "setenv" not in json.dumps(head) and got["aaaa000000000003"]["repeats_every_s"], head
    head, out = await a.ok("run_saved", line=B, item="aaaa000000000002", params={"value": 42})
    assert head["state"] == "done" and head["kind"] == "sequence", (head, out)
    assert "x=42" in out and "sent-to-device]" in out and "from-device]" in out, out
    # the transcript from a character on, now that the job is on disk
    job = head["job"]
    whole, all_of_it = await a.ok("job_status", job=job, after=0)
    assert "more" not in whole and "x=42" in all_of_it, whole
    first, _ = await a.ok("job_status", job=job, after=0, max_chars=256)
    rest, tail = await a.ok("job_status", job=job, after=whole["continue_after"])
    assert first["continue_after"] <= 256 and rest["continue_after"] == whole["continue_after"]
    assert "from-device" not in tail, tail
    await a.no("job_status", "no job that this token started", who="second", job=job)
    await a.no("stop_job", "no job that this token started", who="second", job=job)
    # one that goes on: looked at, then stopped
    await a.ok("release_line", line=B)
    head, _ = await a.ok("run_saved", line=B, item="aaaa000000000003", repeat_for_s=30,
                         wait_s=0.3, who="runner")
    assert head["state"] == "running" and "job_status" in head["hint"], head
    more, out = await a.ok("job_status", who="runner", job=head["job"], wait_s=0.5,
                           after=head["continue_after"])
    assert more["continue_after"] > head["continue_after"] and "echo on" in out, (more, out)
    await a.no("send_and_read", "reserved: nothing was done", who="rig", line=B, text="x")
    head, _ = await a.ok("stop_job", who="runner", job=head["job"])
    assert head["state"] in ("done", "stopped") and "hint" not in head, head
    heard = len(a.board.heard)
    await asyncio.sleep(0.5)
    assert len(a.board.heard) == heard
    # a token without the right to send runs what was saved, and nothing else
    await a.no("send_and_read", "no_right: this token may not use this tool", who="runner", line=B, text="x")
    # a person takes over: the job ends
    a.desk._lines.clear()
    head, _ = await a.ok("run_saved", line=B, item="aaaa000000000003", wait_s=0)
    a.desk.person_acted(B, "op", "typed in the console")
    head, _ = await a.ok("job_status", job=head["job"], wait_s=5)
    assert head["state"] in ("done", "stopped"), head
    print("saved commands: listed, run as jobs of the token, followed, stopped  OK")


# ---------------------------------------------------------------- CAN and Modbus
@lab()
async def test_can(a):
    bus = a.state.config.get_can_bus(CAN)
    bus.tx.enabled = False
    await a.no("can_send", "switched off for this bus", who="asks", line=C,
               frames=[{"id": "1"}])
    head, _ = await a.ok("line_status", line=C)
    assert "switched off" in head["nothing_can_be_sent"] and not a.desk.waiting(), head
    bus.tx.enabled = True
    head, out = await a.ok("can_send", line=C, frames=[{"id": "7DF", "data": "02 01 0C"}],
                           reply_id="7E8", reply_mask="7F8", max_replies=1)
    assert (head["sent"], head["replies"]) == (1, 1) and "7E8 [5] 04 41 0c 1a f8" in out, (head,
                                                                                         out)
    assert "123" not in out and a.peer.received[-1].can_id == 0x7DF, out
    head, out = await a.ok("can_send", line="Bench", listen_s=0.4,
                           frames=[{"id": "18DB33F1x", "data": "01"}, {"id": "100"}], gap_ms=20)
    assert head["sent"] == 2 and "18DAF110x [3] 02 7e 00" in out, (head, out)
    # (enough replies don't keep the later frames back)
    head, out = await a.ok("can_send", line=C, frames=[{"id": "7DF"}] * 4, gap_ms=60,
                           max_replies=1)
    assert (head["sent"], head["replies"]) == (4, 1), (head, out)
    head, out = await a.ok("can_send", line=C, frames=[{"id": "100"}], reply_id="7E8",
                           listen_s=0.2)
    assert out == "" and "nothing came" in head["note"], head
    # the frames of several calls count together
    await a.ok("can_send", line=C, frames=[{"id": "200"}] * 64, listen_s=0)
    await a.no("can_send", "limited to 100 a second", "Possible again", line=C,
               frames=[{"id": "200"}] * 64)
    # gaps longer than a frame may wait for its turn are no reason to give one up
    a.tools.acting._frames.clear()
    bus.tx.max_age_ms, was = 300, bus.tx.max_age_ms
    await a.state.can.restart(CAN)
    await until(lambda: a.state.can.status(CAN)["state"] == "running")
    head, _ = await a.ok("can_send", line=C, frames=[{"id": "201"}] * 6, gap_ms=150, listen_s=0)
    assert head["sent"] == 6 and "not_sent" not in head, head
    bus.tx.max_age_ms = was
    # a refusal of the bus's own names it, and nothing about who acknowledges
    bus.tx.allow_ids = "100-1FF"
    await a.state.can.restart(CAN)
    head, _ = await a.ok("can_send", line=C, frames=[{"id": "300"}], listen_s=0)
    assert "allowed" in head["not_sent"][0]["why"] and "acknowledge" not in head["hint"], head
    bus.tx.allow_ids = ""
    await a.state.can.restart(CAN)
    await until(lambda: a.state.can.status(CAN)["state"] == "running")
    # nobody acknowledges: said for the frame, and that the adapter may still send it
    a.peer.set_online(False)
    await asyncio.sleep(1)
    head, _ = await a.ok("can_send", line=C, frames=[{"id": "300"}], listen_s=0.1)
    assert head["sent"] == 0 and head["not_sent"] == [{"frame": 0, "why": mcp_act.UNSURE}], head
    assert "acknowledges" in head["hint"], head
    # the records say what became of the frames, not what was asked for
    log = a.audited("assistant_send")
    assert "1 frame went out" in log[0] and "4 frames went out" in log[2], log
    assert "0 of 1 frame went out (nobody acknowledged it" in log[-1], log
    a.peer.set_online(True)
    with mock.patch.object(a.state.can.hub(CAN), "submit",
                           side_effect=HubError("tx_disabled", "sending is off")):
        await a.no("can_send", "sending is off", line=C, frames=[{"id": "301"}])
    [last] = a.audited("assistant_send")[len(log):]
    assert "nothing went out" in last and a.desk.activity[-1].result == "not_done", last
    print("CAN: frames go out, replies by identifier, the limit over calls  OK")


@lab()
async def test_modbus(a):
    head, _ = await a.ok("modbus_read", line=G)
    [speed, level] = head["points"]
    assert (speed["min"], speed["max"], speed["writable"]) == (0, 500, True), speed
    assert "writable" not in level and not a.slave.heard, (level, a.slave.heard)
    head, _ = await a.ok("modbus_read", line=G, now=True)
    assert [p["value"] for p in head["points"]] == [107, 109], head
    await a.no("modbus_read", "no_right", "needs the right to send", who="reader", line=G, now=True)
    a.slave.heard.clear()
    head, _ = await a.ok("modbus_write", line=G, point="speed", value=42)
    assert (head["written"], head["read_back"], head["max"]) == (42, 107, 500), head
    assert bytes(a.slave.heard[:6]) == b"\x01\x06\x00\x07\x00\x2a", a.slave.heard
    # a person took over while the write waited for the bus: nothing is written
    a.slave.heard.clear()
    runner = a.state.supervisor.get_runner(GW)
    async with runner._bus_lock.turn(False):
        call = asyncio.ensure_future(a.use("modbus_write", line=G, point="speed", value=43))
        await asyncio.sleep(0.3)
        a.desk.person_acted(G, "op", "restarted it")
    head, _ = await call
    assert "taken_over: nothing was done" in head and not a.slave.heard, head
    print("Modbus: points and their limits, read now, written and read back  OK")


# ---------------------------------------------------------------- the line, and the bounds
@lab()
async def test_reserve_and_restart(a):
    head, _ = await a.ok("reserve_line", line=B, reason="flash\u202e the\x1b[31m board",
                         minutes=20)
    assert head["ends_after_idle_minutes"] == 10, head
    await a.no("send_and_read", "reserved: nothing was done", "device-token:rig", who="second",
               line=B, text="x")
    for who, by in (("rig", "this token"), ("second", "device-token:rig")):
        head, _ = await a.ok("list_lines", who=who, name_contains="board")
        held = head["lines"][0]["reserved"]
        assert held["by"] == by and "\x1b" not in held["reason"] and "\u202e" not in \
            held["reason"], held
    await a.no("reserve_line", "no_right: this token may not use this tool", who="reader", line=B, reason="abc")
    head, _ = await a.ok("release_line", line=B)
    assert head["released"] is True, head
    head, _ = await a.ok("release_line", who="second", line=B)
    assert head["released"] is False, head
    await a.no("send_and_read", "act_ended", who="over", line=B, text="x")
    opens = a.devices["/dev/board"].opens
    head, _ = await a.ok("restart_line", line=B)
    assert head["state"] == "running" and a.devices["/dev/board"].opens == opens + 1, head
    hub = a.state.can.hub(CAN)
    head, _ = await a.ok("restart_line", line=C)
    assert head["state"] == "running" and a.state.can.hub(CAN) is not hub, head
    a.state.config.get_mapping(BOARD).enabled = False
    await a.state.supervisor.apply_mapping(a.state.config.get_mapping(BOARD))
    await a.no("restart_line", "is stopped", line=B)
    await a.no("send_and_read", "A person has to start it", line=B, text="x")
    assert a.state.config.get_mapping(BOARD).enabled is False
    # a port that opens on connect is opened for the call; a read-only line says so
    odd = a.state.config.get_mapping(ODD)
    odd.network.open_on_connect = True
    await a.state.supervisor.apply_mapping(odd)
    await until(lambda: not a.odd.is_open)
    a.odd.on_line = lambda line: a.odd.say(b"here\r\n$ ")
    head, out = await a.ok("send_and_read", line=O, text="hello")
    assert "here" in out, (head, out)
    await until(lambda: not a.odd.is_open)
    a.odd.present = False
    with mock.patch.object(mcp_act, "PORT_OPEN_WAIT_S", 0.5):
        await a.no("send_and_read", "could not be opened", line=O, text="hello")
    odd.network.read_only = True
    await a.no("send_and_read", "read-only", line=O, text="x")
    head, _ = await a.ok("line_status", line=O)
    assert "read-only" in head["nothing_can_be_sent"] and "send" not in head["may"], head
    print("reserved, released; a restart, and none of what a person stopped  OK")


@lab()
async def test_restart_waits(a):
    """A restart that has to wait for another change: the line is looked at again once it is its
    turn, and a call that ended meanwhile restarts nothing."""
    boards, can = a.state.supervisor, a.state.can

    @contextlib.asynccontextmanager
    async def turn():
        async with boards._turn(ODD):
            yield
    for line, wait, running in ((O, lambda: a.state.config_lock, lambda: boards.get_runner(ODD)),
                                (O, turn, lambda: boards.get_runner(ODD)),
                                (C, lambda: can._lock, lambda: can.hub(CAN))):
        for how in ("person", "pause", "cancel", "late"):
            was = running()
            async with wait():
                call = a.begin("restart_line", 5, line=line)
                await until(lambda: any(c.turn for c in a.tools.acting.calls))
                await asyncio.sleep(0.1)
                assert not call.done(), call.result()
                if how in ("person", "late"):
                    a.desk.person_acted(line, "op", "typed in the console")
                elif how == "pause":   # (pause() itself would wait for the lock too)
                    a.desk._pause_now = True
                    a.desk._end_token(line, f"{1:016x}", "op")
                else:
                    await a.cancel(5)
                if how == "late":   # (the call has given up waiting, and says so)
                    st, body = await asyncio.wait_for(call, 4)
            st, body = await asyncio.wait_for(call, 4)
            await asyncio.sleep(0.2)
            assert running() is was, (line, how, "restarted all the same")
            if how != "cancel":
                assert ": nothing was done. " in body["result"]["content"][0]["text"], (how, body)
            note = a.desk.activity[-1]
            assert note.result == "not_done" and "nothing went out" in note.what, (how, note)
            a.desk._pause_now = False
            a.desk._acted.clear()
            a.desk._lines.clear()
        async with wait():
            call = a.begin("restart_line", 6, line=line)
            await asyncio.sleep(0.2)
        st, body = await call
        assert '"restarted":true' in body["result"]["content"][0]["text"], body
        assert running() is not was, line
    print("a restart that waited: not once the line was taken, or the call was over  OK")


@lab()
async def test_bounds(a):
    waits = [asyncio.ensure_future(a.ok("send_and_read", line=line, wait_for="never", timeout_s=3))
             for line in (B, O)]
    await asyncio.sleep(0.3)
    await a.no("send_and_read", "2 calls of this token wait", line=B, text="x")
    await a.ok("list_lines")
    await a.ok("send_and_read", who="second", line=B, text="printenv")   # (another token's)
    await a.ok("release_line", who="second", line=B)
    for w in waits:
        assert (await w)[0]["ended"] == "timeout"
    assert not a.tools.acting._waiting
    # two commands at once on one line: the answers would mix
    first = asyncio.ensure_future(a.ok("send_and_read", line=B, text="sleep 1"))
    await until(lambda: a.board.heard.endswith(b"sleep 1\r"))
    await a.no("send_and_read", "One command at a time", line=B, text="version")
    await a.no("set_lines", "One command at a time", line=B, dtr=True)
    assert "=> " in (await first)[1] and b"version" not in a.board.heard, a.board.heard
    # in a batch: reading, but no acting
    call = {"jsonrpc": "2.0", "method": "tools/call"}
    heard = len(a.board.heard)
    st, body = await a.rpc("batch", batch=[
        {**call, "id": 1, "params": {"name": "send_and_read", "arguments": {"line": B,
                                                                            "text": "x"}}},
        {**call, "id": 2, "params": {"name": "list_lines", "arguments": {}}}])
    by_id = {m["id"]: m["result"] for m in body}
    assert by_id[1]["isError"] and "a request of its own" in by_id[1]["content"][0]["text"], body
    assert not by_id[2]["isError"] and len(a.board.heard) == heard, body
    await a.ok("list_lines")
    assert list(a.tools.budget._left) == [f"device {1:016x}"], a.tools.budget._left
    print("calls that wait are bounded; a batch only reads; the budget is the token's  OK")


# ---------------------------------------------------------------- the whole of it
def test_lab():
    """A real server, two boards on pseudo-terminals, a CAN bus; one token for one board."""
    if sys.platform == "win32":
        print("SKIP (part): the lab needs pseudo-terminals, which Windows doesn't have")
        return
    asyncio.run(_lab())


async def _lab():
    board, other = (UBootSim(linux=True, tick=0.03, env={"bootdelay": "2", "serial#": n})
                    for n in ("S-1", "S-2"))
    ptys = [await PtySim(s).start() for s in (board, other)]
    cfg = config(f"lab-{uuid.uuid4().hex[:6]}")
    cfg["mappings"] = cfg["mappings"][:2]
    for m, p in zip(cfg["mappings"], ptys):
        m["serial"]["port"] = p.path
    cfg["can_buses"][1]["adapter"]["channel"] = cfg["can_buses"][0]["adapter"]["channel"]
    cfg["device_tokens"] = [token(1, "rig", lines=[B, C])]
    server = await asyncio.to_thread(lambda: Server(cfg).__enter__())
    try:
        import http.client
        port = int(server.base.rsplit(":", 1)[1].strip("/"))

        def rest(method, path, body=None, who="rig", timeout=60, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            try:
                conn.request(method, path, json.dumps(body) if body is not None else None,
                             {"Authorization": f"Bearer {raw_token(who)}",
                              "Content-Type": "application/json", **(headers or {})})
                r = conn.getresponse()
                return r.status, json.loads(r.read() or b"null")
            finally:
                conn.close()

        async def use(name, timeout=60, **args):
            st, body = await asyncio.to_thread(rest, "POST", "/mcp", {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": args}}, "rig", timeout,
                {"MCP-Protocol-Version": "2025-11-25"})
            assert st == 200, (st, body)
            texts = [c["text"] for c in body["result"]["content"]]
            return (texts[0] if body["result"]["isError"] else json.loads(texts[0]),
                    texts[1] if len(texts) > 1 else "")

        for _ in range(100):
            head, _ = await use("list_lines")
            if all(r["state"] == "running" for r in head["lines"]):
                break
            await asyncio.sleep(0.1)
        assert sorted(r["line"] for r in head["lines"]) == sorted([B, C]), head
        # the assistant looks, reserves, resets the board and stops it in the boot prompt
        head, _ = await use("reserve_line", line=B, reason="Read the board's boot settings")
        assert "reserved_until" in head, head
        head, out = await use("send_and_read", line=B, text="", wait_for="login: ")
        if "login: " not in out:   # (it was still booting)
            head, out = await use("send_and_read", line=B, wait_for="login: ", timeout_s=20)
        for text in ("root", "secret"):
            head, out = await use("send_and_read", line=B, text=text)
        assert head["device_waits_at"] == "prompt", (head, out)
        head, out = await use("send_and_read", line=B, text="reboot", reply_when="Hit any key",
                              reply=" ", wait_for="=> ", timeout_s=30)
        assert board.state == "prompt" and out.count("U-Boot 2023.01") == 1, (head, out)
        head, out = await use("send_and_read", line=B, text="printenv serial#")
        assert "serial#=S-1" in out and head["ended"] == "prompt", (head, out)
        # (a pseudo-terminal has no DTR: said, not hidden)
        head, _ = await use("set_lines", line=B, action="Reset")
        assert isinstance(head, str) and "can't be reset this way" in head, head
        head, out = await use("run_saved", line=B, item="aaaa000000000002",
                              params={"value": "7"})
        assert head["state"] == "done" and "x=7" in out, (head, out)
        # a real client that hangs up while its command runs: the same call gets the answer
        heard = board.heard.count(b"sleep 2\r")
        try:
            await use("send_and_read", timeout=0.8, line=B, text="sleep 2", timeout_s=10)
            raise AssertionError("the client did not give up")
        except OSError:
            pass
        head, out = await use("send_and_read", line=B, text="sleep 2", timeout_s=10)
        assert "nothing was sent again" in str(head.get("repeated")) and "=> " in out, (head, out)
        assert board.heard.count(b"sleep 2\r") == heard + 1, board.heard[-60:]
        # CAN: another node on the bus hears it and answers
        sending = asyncio.ensure_future(use("can_send", line=C, frames=[{"id": "7DF",
                                            "data": "0201"}], reply_id="7E8", listen_s=5,
                                            max_replies=1))
        await asyncio.sleep(0.5)
        st, body = await asyncio.to_thread(
            rest, "POST", f"/api/v1/can/buses/{CAN2}/send",
            {"id": "7E8", "data": "0441"}, "operator")
        assert st in (200, 202), (st, body)
        head, out = await sending
        assert head["replies"] == 1 and "7E8 [2] 04 41" in out, (head, out)
        # the other board: every way to it is closed, over MCP and the REST API
        for name, more in (("send_and_read", {"text": "x"}), ("set_lines", {"dtr": True}),
                           ("send_break", {}), ("restart_line", {}), ("read_output", {}),
                           ("run_saved", {"item": "aaaa000000000001"})):
            for line in (f"m-{OTHER}", "Neighbour"):
                head, _ = await use(name, line=line, **more)
                assert head == mcp.NO_LINE, (name, head)
        for method, path, body in (("POST", f"/mappings/{OTHER}/exchange", {"text": "x"}),
                                   ("POST", f"/mappings/{OTHER}/break", {}),
                                   ("POST", f"/mappings/{OTHER}/restart", None)):
            st, said = await asyncio.to_thread(rest, method, "/api/v1" + path, body)
            assert st == 403, (path, st, said)
        head, _ = await use("release_line", line=B)
        assert head["released"] is True, head
        await asyncio.sleep(0.3)
        assert not other.heard and other.boots == 1, bytes(other.heard)
    finally:
        await asyncio.to_thread(server.__exit__, None, None, None)
        for p in ptys:
            p.close()
    print("the lab: an assistant resets a board, works in its boot prompt, and the board beside "
          "it never gets a byte  OK")


def main() -> None:
    wanted = sys.argv[1:]
    for test in [v for k, v in list(globals().items()) if k.startswith("test_")]:
        if not wanted or any(w in test.__name__ for w in wanted):
            t0 = time.monotonic()
            test()
            print(f"    ({test.__name__}: {time.monotonic() - t0:.1f} s)", flush=True)
    print("\nPASS: the acting tools of the MCP endpoint")


if __name__ == "__main__":
    main()
