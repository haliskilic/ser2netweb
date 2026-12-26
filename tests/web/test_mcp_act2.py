"""An AI assistant's calls that end early, and what they leave behind (ser2netweb/web/mcp_act.py,
sequences/pieces.py, unfinished.py), in the lab of test_mcp_act.py:
  * two clients with one token and the same request ids: the session of each tells whose call a
    cancel ends; without one, none when it could be either;
  * a closed connection: the cancel of revision 2026-07-28, and of no older one;
  * half a command that a cut write, or a stopped job, left at the prompt: the next call there is
    told once, and how to clear it;
  * a write that takes long on the line: in pieces, stopped between two of them, the port free,
    and nothing in it that ser2netweb sends by itself;
  * what a call that ended says of what went out, and what the audit log keeps;
  * frames whose answer was lost, a cancel without a budget; a restart that had to wait.

Run: python3 tests/web/test_mcp_act2.py [name ...]
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._device import until
from tests.web.test_mcp_act import (BOARD, CAN, GW, NEW, ODD, OLD, B, C, Client, G, O, lab, run)

from ser2netweb.web import mcp_act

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
        "a label for assistant tokens; the others' answer is as ever", given)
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
    # ... also within one tick of the clock (16 ms on Windows before Python 3.13)
    await cut(rid=17)
    look = a.desk.unfinished
    half, now = look._lines[O], max(runner.inputs.values())
    look._lines[O] = dataclasses.replace(half, at=now)
    assert look._stands(O, look._lines[O]), "its own last byte"
    assert look.look(O, "", b"\x03") == "" and look.look(O, "", b"version\r") == ""
    a.tools.acting.acts.clear()
    # (somebody else in the same tick: it no longer stands there alone)
    await cut(rid=18)
    half, now = look._lines[O], max(runner.inputs.values())
    await runner.serial_write(b"x", "client 10.0.0.5:51234")
    runner.inputs["client 10.0.0.5:51234"] = now
    look._lines[O] = dataclasses.replace(half, at=now)
    assert look.look(O, "", b"version\r") == ""
    # (... also when that is what cut it off)
    assert half.writer in runner.inputs, (half, runner.inputs)
    look.left(O, half.who, half.data, now, False, half.writer)
    assert look.look(O, half.who) == ""
    await until(lambda: odd.heard.endswith(b"x"))
    runner.inputs.clear()
    a.tools.acting.acts.clear()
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
            # (never moved: -inf, as 590 s ago is before 0 on a computer that started just now)
            kept, runner.lines_moved = look._lines[O], float("-inf")
            runner.inputs.clear()
            look._lines[O] = dataclasses.replace(kept, at=kept.at - 590)
            assert look._stands(O, look._lines[O])
            look._lines[O] = dataclasses.replace(kept, at=kept.at - 601)
        await a.ok("send_and_read", line=O, text="version", timeout_s=0.2)
    # a frame given as hex is no line at a prompt: ctrl-c is no advice for it, and a frame that
    # begins with 03 or 0d clears nothing; all of what went out counts, a 0d in it too
    async def cut_frame(rid):
        a.tools.acting.acts.clear()
        odd.heard.clear()
        call = a.begin("send_and_read", rid, line=O, hex="02 0d 03 41 42 43 44 45 46", char_delay_ms=60)
        await until(lambda: len(odd.heard) >= 4)
        await a.cancel(rid)
        await asyncio.wait_for(call, 1)
        a.desk._lines.clear()
        return bytes(odd.heard)
    for n, after in enumerate(({"hex": "03 06 00 01"}, {"hex": "0d"}, {"text": "version"})):
        half = await cut_frame(40 + n)
        said = await a.no("send_and_read", f"cut off after {len(half)} bytes ({half.hex(' ')}). ",
                          "drops an unfinished frame after its own timeout: wait that long",
                          line=O, **after)
        assert "ctrl-" not in said and "prompt" not in said and odd.heard == half, said
        await a.ok("send_and_read", line=O, timeout_s=0.2, **after)
    a.state.config.console_library["shared"].append(
        {"id": "aaaa0000000000fd", "kind": "sequence", "name": "Frame", "char_delay_ms": 100,
         "steps": [{"type": "send", "hex": "02 0d 03 41 42 43 44 45 46"}]})
    head, _ = await a.ok("run_saved", line=O, item="aaaa0000000000fd", wait_s=0)
    await until(lambda: odd.heard.endswith(b"\x02\r\x03A"))
    await a.ok("stop_job", job=head["job"])
    await a.no("send_and_read", "The last binary write", "(02 0d 03 41", line=O, text="version")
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
async def test_own_writes(a):
    """What ser2netweb sends to the device by itself never lands inside a slow write: the poll
    string skips its turn, the close string comes after it. An MQTT message is somebody's (it may be
    a stop command): it goes out at once and ends the write, as a client's bytes do."""
    odd, port = a.odd, a.state.config.get_mapping(ODD).network.port
    odd.echoes = False
    async with a.state.edit_config():
        m = a.state.config.get_mapping(ODD)
        m.serial.baudrate, m.options.closestr = 1200, "<BYE>"
        m.options.poll_string, m.options.poll_interval_s = "?POLL?\\r", 0.1
        m.options.poll_with_clients = True
    opens = odd.opens
    await a.state.supervisor.restart_mapping(m)
    await until(lambda: odd.opens > opens and odd.is_open)
    runner = a.state.supervisor.get_runner(ODD)
    runner.serial_instance.baudrate = 1200   # (200 bytes: 1.7 s)
    runner._mqtt, runner._tx_topic = mock.Mock(), "lab/tx"
    messages = asyncio.ensure_future(runner._mqtt_tx_loop())
    try:
        await until(lambda: b"?POLL?\r" in odd.heard)
        long, slow = b"y" * 200 + b"\r", b"setenv bootcmd run_test\r"
        shapes = ((long, {"text": "y" * 200}),
                  (slow, {"text": slow[:-1].decode(), "char_delay_ms": 40}),
                  (long[:-1], {"reply_when": "Hit", "reply": "y" * 200}))
        for sent, args in shapes:
            _r, w = await asyncio.open_connection("127.0.0.1", port)
            await until(lambda: len(runner._clients) == 1)
            odd.heard.clear()
            call = asyncio.ensure_future(a.ok("send_and_read", line=O, timeout_s=3, wait_for="done",
                                              **args))
            if "reply" in args:
                await asyncio.sleep(0.1)
                odd.say(b"Hit any key\r\n")
            # in the middle of it the last client leaves
            await until(lambda: sent[:3] in odd.heard)
            w.close()
            await until(lambda: b"<BYE>" in odd.heard)
            heard = bytes(odd.heard)
            assert sent in heard, (args, heard)
            start = heard.index(sent)
            assert heard.index(b"<BYE>") >= start + len(sent) and heard.count(b"<BYE>") == 1, heard
            await until(lambda: b"?POLL?\r" in odd.heard[start + len(sent):])   # (it goes on)
            odd.say(b"done\r\n")
            await asyncio.wait_for(call, 2)
        assert not runner._undivided and not runner._deferred
        # a message in the middle of it
        for sent, args in shapes:
            odd.heard.clear()
            call = a.begin("send_and_read", 7, line=O, timeout_s=3, wait_for="done", **args)
            if "reply" in args:
                await asyncio.sleep(0.1)
                odd.say(b"Hit any key\r\n")
            await until(lambda: sent[:3] in odd.heard)
            runner._on_mqtt_tx("lab/tx", b"<STOP>")
            t = time.monotonic()
            await until(lambda: b"<STOP>" in odd.heard)
            assert time.monotonic() - t < 0.1, "it waited"
            _st, body = await asyncio.wait_for(call, 1)
            before, _, after = bytes(odd.heard).partition(b"<STOP>")
            n = len(before) - before.index(sent[:3])
            assert before.endswith(sent[:n]) and 3 <= n < len(sent), (n, before)
            await asyncio.sleep(0.4)
            after = bytes(odd.heard).partition(b"<STOP>")[2]
            assert not after.replace(b"?POLL?\r", b""), after   # (nothing more of it)
            runner._mqtt.publish_raw.assert_called_with("lab/tx/result", b"ok")
            said = body["result"]["content"][0]["text"]
            assert "Another client wrote to this line meanwhile. Look at the line" in said, said
            if "reply" in args:
                head = json.loads(said)
                assert head["hint"].startswith(f"reply was cut off: only {n} of 200 bytes of it went "
                                               "out. Another") and head["ended"] == "in_use", head
            else:
                assert said.startswith("in_use: the call was ended. This went out before: "
                                       f"{n} of {len(sent)} bytes."), said
            assert not a.desk.unfinished.look(O, "")   # (the message came after it)
            runner.inputs.clear()
            a.desk._lines.clear()
    finally:
        messages.cancel()
        runner._mqtt = None
    print("the poll string, the close string: never inside a slow write; MQTT ends it  OK")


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
        # ... nor while somebody's work runs there that the restart would end: a job, and on a bus
        # also what other actions leave alone (frames sent again and again)
        was, job = running(), mock.Mock(kind="sequence", title="Flash")
        job.who.label, job.who.rest = "op", False
        with contextlib.ExitStack() as theirs:
            async with wait():
                call = a.begin("restart_line", 6, line=line)
                await until(lambda: any(c.turn for c in a.tools.acting.calls))
                await asyncio.sleep(0.1)
                assert not call.done(), call.result()
                theirs.enter_context(mock.patch.object(a.state.can, "senders", lambda *_: ["op"])
                                     if line == C else
                                     mock.patch.object(a.state.sequences, "running_on",
                                                       lambda *_: [job]))
            st, body = await asyncio.wait_for(call, 4)
        said = body["result"]["content"][0]["text"]
        assert said.startswith("in_use: nothing was done. ") and "(started by op)" in said, said
        assert "Leave the line alone until that has ended" in said and " again in " not in said
        assert running() is was, (line, "restarted all the same")
        async with wait():
            call = a.begin("restart_line", 6, line=line)
            await asyncio.sleep(0.2)
        st, body = await call
        assert '"restarted":true' in body["result"]["content"][0]["text"], body
        assert running() is not was, line
    print("a restart that waited: not once the line was taken, or the call was over  OK")


if __name__ == "__main__":
    run(globals(), "calls of the acting tools that end early")
