"""One REST call: bytes to the device and its answer (3.13.0; sequences/exchange.py, POST
/api/v1/mappings/{mid}/exchange).

  - on a stand-in port: each end (delimiter, also cut across reads and with bytes after it;
    length; regex; a gap; max_bytes; the timeout with a half answer; nothing at all), the bytes
    00 and FF whole, what came before the question left out, several ends at once: the first;
  - it holds the port: another writer's bytes meanwhile are discarded and counted, a job's
    hold is busy; calls take turns, and one that gets none is refused; a client that hangs up
    ends its hold; a port that takes nothing, or goes away; open on connect;
  - what it leaves: a session in the caller's name in the history, no job, no log line unless
    something was discarded, one bounded audit record;
  - over a real server on a pseudo-terminal: the three forms of the question and the answer,
    line endings and the console encoding, roles, every refusal.

Run: python3 tests/serial/test_exchange.py
"""
import asyncio
import base64
import copy
import json
import os
import select
import sys
import threading
import time
import types
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port
from tests._slowport import SlowPort, running

from ser2netweb import linesteps
from ser2netweb.config import MappingConfig
from ser2netweb.engine.writerhold import WriterHold
from ser2netweb.sequences import exchange as ex
from ser2netweb.sequences.engine import LinkError
from ser2netweb.sequences.pieces import Pieces
from ser2netweb.sequences.port import Busy, attach
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.routes import line_calls

OP, VIEW, PW = "op-" + "x" * 30, "view-" + "x" * 30, "exchange-pass-1"
WHO = types.SimpleNamespace(user="ci", label="ci", ip="10.0.0.9", role="operator", rest=True, actor=None)


def _mapping(**network):
    return MappingConfig.from_dict({
        "id": "m1", "name": "M1", "serial": {"port": "/dev/fake"},
        "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": free_port(), **network}})


class Device:
    """A device on the stand-in port: hears what is written and answers `answers` (delay s,
    bytes) after each question."""

    def __init__(self, port):
        self.port, self.answers, self.questions = port, [], []
        port.pace(1_000_000)
        self.task = asyncio.ensure_future(self._run())

    async def _run(self):
        while True:
            await asyncio.sleep(0.005)
            if self.port.heard:
                self.questions.append(bytes(self.port.heard))
                self.port.heard.clear()
                for delay, data in list(self.answers):
                    await asyncio.sleep(delay)
                    self.port.say(data)


async def ask(runner, until, data=b"?\r", timeout=2.0, max_bytes=ex.REPLY_MAX, on_sent=lambda: None):
    return await ex.exchange(runner, data, until, timeout, max_bytes, WHO, "utf-8", on_sent)


async def opened(port, n=1):
    while port.opens < n:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)


def test_ends():
    async def run():
        port, logs = SlowPort(), []
        async with running(_mapping(), port, logs) as runner:
            await opened(port)
            dev = Device(port)
            port.say(b"old news\r\n")
            await asyncio.sleep(0.05)
            for answers, until, kw, want in (
                    ([(0, b"12.4"), (0.03, b" kg\r"), (0.03, b"\nnext")], ex.Until(delimiter=b"\r\n"), {},
                     (b"12.4 kg\r\n", "delimiter", 4)),
                    ([(0, b"\x00\xff\x00"), (0.03, b"\xff\x01\x02")], ex.Until(length=5), {}, (b"\x00\xff\x00\xff\x01", "length", 1)),
                    ([(0, b"T="), (0.03, b"23.5 C")], ex.Until(regex=r"T=\d+\.\d"), {}, (b"T=23.5 C", "regex", 0)),
                    ([(0, b"abc"), (0.05, b"def")], ex.Until(gap_ms=300), {}, (b"abcdef", "gap", 0)),
                    ([(0, b"x" * 50)], ex.Until(gap_ms=300), {"max_bytes": 20}, (b"x" * 20, "max", 30)),
                    ([(0, b"half")], ex.Until(delimiter=b"\n"), {"timeout": 0.3}, (b"half", "timeout", 0)),
                    ([(0, b"half")], ex.Until(gap_ms=9000), {"timeout": 0.3}, (b"half", "timeout", 0)),
                    ([], ex.Until(gap_ms=50), {"timeout": 0.3}, (b"", "timeout", 0)),
                    # several: whichever comes first in what came
                    ([(0, b"ab;cdef")], ex.Until(delimiter=b";", length=5, gap_ms=300), {}, (b"ab;", "delimiter", 4)),
                    ([(0, b"abcdef;")], ex.Until(delimiter=b";", length=5), {}, (b"abcde", "length", 2))):
                dev.answers = answers
                r = await ask(runner, until, **kw)
                assert (r.data, r.ended, r.more) == want, (until, r)
                assert r.ms < 5000, r   # (a loaded computer: the regex worker starts slowly)
                await asyncio.sleep(0.05)
            assert dev.questions == [b"?\r"] * 10, dev.questions
            assert runner.writer_hold is None and not runner._monitors
            assert not any("holds the serial port" in x or "released" in x for x in logs), logs
            dev.task.cancel()
    asyncio.run(run())
    print("exchange: each end, exact bytes, nothing from before the question  OK")


def test_hold_and_turns():
    async def run():
        port, logs = SlowPort(), []
        async with running(_mapping(), port, logs) as runner:
            await opened(port)
            dev = Device(port)
            dev.answers = [(0.3, b"A\n")]
            nl = ex.Until(delimiter=b"\n")
            one = asyncio.create_task(ask(runner, nl))
            await asyncio.sleep(0.1)
            assert not await runner.serial_write(b"noise", "client 1.2.3.4:5"), "another writer got between"
            two = asyncio.create_task(ask(runner, nl, b"2\r"))
            assert (await one).data == b"A\n" and (await two).data == b"A\n"
            assert dev.questions == [b"?\r", b"2\r"], dev.questions
            assert any("5 bytes from other writers were discarded" in x for x in logs), logs
            # no turn within its time
            slow = asyncio.create_task(ask(runner, nl))
            await asyncio.sleep(0.05)
            try:
                await ask(runner, nl, timeout=0.1)
                raise AssertionError("two at once")
            except ex.NoTurn:
                pass
            await slow
            # another job's hold
            hold = WriterHold("a sequence", "j1")
            runner.hold_writers(hold)
            try:
                await ask(runner, nl)
                raise AssertionError("asked under a job's hold")
            except Busy:
                pass
            runner.release_writers(hold)
            # a pattern under way: the wait for it is part of the call's time, nothing is sent
            asked, sent = len(dev.questions), []
            play = asyncio.create_task(runner.play_lines(linesteps.parse("rts on, 1500 ms, rts off"), "me"))
            await asyncio.sleep(0.05)
            t0 = time.monotonic()
            try:
                await ask(runner, nl, timeout=0.3, on_sent=lambda: sent.append(1))
                raise AssertionError("asked during a pattern")
            except Busy:
                assert 0.2 < time.monotonic() - t0 < 1, time.monotonic() - t0
            assert not sent and len(dev.questions) == asked and runner.writer_hold is None
            await play
            # the last job's end under way counts too
            async def last():
                await asyncio.sleep(1)
            runner._later(last())
            t0 = time.monotonic()
            try:
                await ask(runner, nl, timeout=0.3)
                raise AssertionError("asked before the last job's end")
            except Busy:
                assert 0.2 < time.monotonic() - t0 < 0.9, time.monotonic() - t0
            await runner.deferred_done()
            # a client that hangs up: the hold ends, the next one goes on
            gone = types.SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, True))
            t0 = time.monotonic()
            try:
                await line_calls.while_connected(gone, ask(runner, ex.Until(length=999), timeout=30))
                raise AssertionError("went on for nobody")
            except line_calls.Hung:
                assert time.monotonic() - t0 < 3 and runner.writer_hold is None
            await asyncio.sleep(0.4)
            assert (await ask(runner, nl)).data == b"A\n"
            # the port takes nothing, then goes away while the answer is awaited
            port.pace(0)
            port.waiting += b"x" * (70 * 1024)
            port.writer.room.clear()
            for step in ("stuck", "gone", "closed"):
                if step == "gone":
                    port.waiting.clear()
                    port.writer.room.set()
                    port.present = False
                try:
                    if step == "gone":
                        waiting = asyncio.create_task(ask(runner, nl, timeout=20))
                        await asyncio.sleep(0.1)
                        port.fail(OSError("unplugged"))
                        t0 = time.monotonic()
                        try:
                            await waiting
                            raise AssertionError("an answer from a port that is gone")
                        except LinkError as e:
                            assert e.reason == "port" and time.monotonic() - t0 < 0.3, e
                        continue
                    await ask(runner, nl, timeout=0.3)
                    raise AssertionError(step)
                except LinkError as e:
                    assert e.reason == "port", (step, e)
                    assert (step == "stuck") == ("not sending" in str(e)), (step, e)
            dev.task.cancel()
        assert runner.writer_hold is None
    asyncio.run(run())
    print("exchange: alone on the port, in turns, a caller that hangs up, a port that is gone  OK")


def request(body, gone=lambda: False):
    raw = json.dumps(body).encode()

    async def value(x):
        return x
    return types.SimpleNamespace(
        path_params={"mid": "m1"}, json=lambda: value(body), body=lambda: value(raw),
        is_disconnected=lambda: value(gone()), state=types.SimpleNamespace(),
        client=types.SimpleNamespace(host="10.0.0.9"), headers={}, cookies={},
        scope={"type": "http", "path": "/api/v1/mappings/m1/exchange", "root_path": ""},
        url=types.SimpleNamespace(path="/api/v1/mappings/m1/exchange"))


def test_after_it_was_sent():
    """Whatever comes after the bytes went out is recorded, and says so."""
    async def run():
        port, logs, noted = SlowPort(), [], []
        m = _mapping()
        async with running(m, port, logs) as runner:
            await opened(port)
            dev = Device(port)
            calls = line_calls.LineCalls(types.SimpleNamespace(
                config=types.SimpleNamespace(get_mapping=lambda mid: m, admin_ui=None),
                supervisor=types.SimpleNamespace(get_runner=lambda mid: runner),
                exchange_records=types.SimpleNamespace(note=lambda *a, **k: noted.append(a[2:4]))))

            async def call(body, **kw):
                noted.clear()
                r = await calls.exchange_post(request(body, **kw))
                return r.status_code, json.loads(r.body)
            record = [("api_exchange", "M1")]
            t0 = time.monotonic()
            st, _got = await call({"text": "reload", "timeout_s": 20}, gone=lambda: time.monotonic() - t0 > 0.3)
            assert (st, noted) == (499, record) and dev.questions == [b"reload\r"], (st, noted, dev.questions)
            dev.answers = [(0, b"a" * 40 + b"!")]
            st, got = await call({"text": "reboot", "until": {"regex": "(a+)+$"}})
            assert (st, got["error"], got["sent"]) == (422, "regex", True) and noted == record, (st, got)
            assert "were sent" in got["detail"], got
            dev.answers = []
            st, got = await call({"text": "x", "timeout_s": 0.1})
            assert (st, got["sent"]) == (504, True) and noted == record, (st, got)
            # a device that never stops: the time is over all the same, also with a regex
            stop = []

            async def chatter():
                while not stop:
                    port.say(b"x")
                    await asyncio.sleep(0)
            talk = asyncio.create_task(chatter())
            for until in ({"regex": "NEVER"}, {"gap_ms": 50}):
                t0 = time.monotonic()
                st, got = await asyncio.wait_for(call({"text": "?", "until": until, "timeout_s": 0.5}), 20)
                assert st == 200 and got["ended"] in ("timeout", "max"), got
                assert time.monotonic() - t0 < 5, (until, time.monotonic() - t0)
            stop.append(1)
            await talk
            # many exchanges beside a client that writes: few log lines
            n = len(logs)
            dev.answers = [(0.02, b"A\n")]
            for _ in range(10):
                task = asyncio.create_task(ask(runner, ex.Until(delimiter=b"\n")))
                await asyncio.sleep(0.01)
                await runner.serial_write(b"k", "client 1.2.3.4:5")
                await task
            assert len(logs) - n <= 2, logs[n:]
            # the port goes away: said at once, and recorded; closed before: nothing was sent
            dev.answers = []
            t0 = time.monotonic()
            task = asyncio.create_task(call({"text": "q", "timeout_s": 20}))
            await asyncio.sleep(0.2)
            port.fail(OSError("unplugged"))
            st, got = await task
            assert (st, got["error"], got["sent"]) == (409, "port", True) and noted == record, (st, got)
            assert time.monotonic() - t0 < 3
            st, got = await call({"text": "q", "timeout_s": 1})
            assert (st, got["error"]) == (409, "port") and "sent" not in got and not noted, (st, got, noted)
            dev.task.cancel()
    asyncio.run(run())
    print("exchange: recorded once it was sent, its end in time, a port that goes away  OK")


def test_in_pieces():
    """An assistant token's bytes (exchange(out=Pieces)): never more than a moment of the line's
    time in the port, no gap between them, a look before each; the others' go in whole."""
    async def run():
        port, logs = SlowPort(), []
        async with running(_mapping(), port, logs) as runner:
            await opened(port)
            port.pace(960)   # (9600 baud)
            byte_s, writes, real = 1 / 960, [], runner.serial_write

            async def write(data, *args, **kw):
                writes.append(len(data))
                got = await real(data, *args, **kw)
                most[0] = max(most[0], len(port.waiting))
                return got
            runner.serial_write = write
            most, data = [0], bytes(range(256)) * 5
            out, looks = Pieces(data, byte_s), []
            began = time.monotonic()
            r = await ex.exchange(runner, data, ex.Until(gap_ms=50), 0.3, 100, WHO, "utf-8",
                                  before=lambda: looks.append(out.sent), out=out)
            took = time.monotonic() - began
            assert r.ended == "timeout" and out.whole and out.said() == "1280 bytes", r
            assert len(writes) == len(looks) == 7 and max(writes) == 192, (writes, looks)
            assert most[0] <= 400, ("in the port at once", most)
            assert port.heard == data and 1.2 < took < 2.2, (took, len(port.heard))
            # the look before one of them says no: it ends there, and says how much went
            port.heard.clear()
            out, sent = Pieces(data, byte_s), []

            def look():
                if out.sent >= 384:
                    raise ValueError("stop")
            try:
                await ex.exchange(runner, data, ex.Until(gap_ms=50), 1, 100, WHO, "utf-8",
                                  lambda: sent.append(out.sent), look, out)
                raise AssertionError("it went on")
            except ValueError as e:
                assert str(e) == "stop", e
            await asyncio.sleep(0.5)
            assert sent == [384] and port.heard == data[:384] and not out.whole, (sent, port.heard)
            assert out.said() == "384 of 1280 bytes" and runner.writer_hold is None
            # a port that sends no more (flow control): no piece is added to what it holds
            port.pace(0)
            port.heard.clear()
            out = Pieces(data, byte_s)
            try:
                await ex.exchange(runner, data, ex.Until(gap_ms=50), 0.4, 100, WHO, "utf-8",
                                  out=out)
                raise AssertionError("sent to a port that is held up")
            except LinkError as e:
                assert e.reason == "port" and "flow control" in str(e), e
            assert out.sent == 192 == len(port.waiting), (out.sent, len(port.waiting))
            # ... with a pause between two characters: one at a time, at the line's own speed
            port.pace(960)
            await asyncio.sleep(0.3)
            began, slow = time.monotonic(), Pieces(b"x" * 30, byte_s, 0.01)
            async with attach(runner, "t", exclusive=False) as held:
                await slow.send(held.link, lambda: None, 1.0)
            assert slow.whole and len(slow.parts) == 30 and time.monotonic() - began > 0.3
            # ... the port is closed and opened again between two of them: it ends there
            slow, opens = Pieces(b"x" * 30, byte_s, 0.01), []

            def reopen():
                if slow.sent == 5 and not opens:
                    opens.append(1)
                    runner._link.serial = copy.copy(runner._link.serial)
            async with attach(runner, "t", exclusive=False) as held:
                try:
                    await slow.send(held.link, reopen, 1.0)
                    raise AssertionError("it went on in what was just opened")
                except LinkError as e:
                    assert e.reason == "port" and "opened again" in str(e) and slow.sent == 5, e
            # anybody else's: all of it at once
            writes.clear()
            await ask(runner, ex.Until(gap_ms=50), data, timeout=0.1)
            assert writes == [1280], writes
    asyncio.run(run())
    print("in pieces: a moment of line time at once, a look before each, the count  OK")


def test_open_on_connect():
    async def run():
        port = SlowPort()
        async with running(_mapping(open_on_connect=True, port_linger_s=0.1), port, []) as runner:
            assert port.opens == 0

            async def answer():
                await opened(port)
                port.pace(1_000_000)
                await asyncio.sleep(0.05)
                port.say(b"ok\n")
            task = asyncio.create_task(answer())
            r = await ask(runner, ex.Until(delimiter=b"\n"))
            await task
            assert r.data == b"ok\n" and port.opens == 1, r
    asyncio.run(run())
    print("exchange: opens an open-on-connect port for itself  OK")


def _api(srv, body, mid="scale0000001", token=OP):
    req = urllib.request.Request(f"{srv.base}/api/v1/mappings/{mid}/exchange", method="POST",
                                 data=body if isinstance(body, bytes) else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_server():
    if not hasattr(os, "openpty"):
        print("SKIP: no pseudo-terminals on this platform")
        return
    import tty
    master, slave = os.openpty()
    tty.setraw(slave)
    asked, stop = [], threading.Event()
    replies = {b"W\r": b"  12.40 kg\r\n", b"\x02\x00\xff": b"\x06\x00\xff\x80",
               "ağ\r\n".encode("iso-8859-9"): "ğüş\n".encode("iso-8859-9")}

    def device():
        while not stop.is_set():
            try:
                if select.select([master], [], [], 0.1)[0]:
                    q = os.read(master, 4096)
                    asked.append(q)
                    if q in replies:
                        os.write(master, replies[q])
            except OSError:
                return
    threading.Thread(target=device, daemon=True).start()

    def mapping(mid, name, port, **network):
        return {"id": mid, "name": name, "serial": {"port": port}, "options": {"console_encoding": "iso-8859-9"},
                "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": free_port(), **network}}
    conf = {"users": [{"username": "op", "password_hash": hash_password(PW), "role": "operator", "pwd_version": 1}],
            "api_tokens": [{"id": f"{i:016x}", "name": r, "sha256": hash_token(t), "role": r, "created": 1}
                           for i, (t, r) in enumerate(((OP, "operator"), (VIEW, "viewer")), 1)],
            "mappings": [mapping("scale0000001", "Scale", os.ttyname(slave)),
                         mapping("ro0000000001", "Tap", "/dev/ttyNOPE-ro", read_only=True),
                         mapping("gone00000001", "Gone", "/dev/ttyNOPE-gone"),
                         mapping("bus000000001", "Bus", "/dev/ttyNOPE-bus", protocol="modbus")]}
    try:
        with Server(conf) as srv:
            end = time.monotonic() + 15
            while "serial open: " + os.ttyname(slave) not in srv.output() and time.monotonic() < end:
                time.sleep(0.1)
            st, got = _api(srv, {"text": "W", "until": {"delimiter": "\\r\\n"}})
            assert st == 200 and got["reply"]["text"] == "  12.40 kg\r\n" and got["ended"] == "delimiter", got
            assert _api(srv, {"text": "W", "until": {"delimiter": "\r\n"}})[1]["reply"] == got["reply"], "a JSON CR LF"
            raw = b"\x06\x00\xff\x80"
            for q in ({"hex": "02 00 FF"}, {"base64": base64.b64encode(b"\x02\x00\xff").decode()}):
                st, got = _api(srv, {**q, "until": {"length": 4}})
                assert st == 200 and got["bytes"] == 4 and base64.b64decode(got["reply"]["base64"]) == raw, got
                assert got["reply"]["hex"] == "06 00 ff 80", got
            st, got = _api(srv, {"text": "ağ", "eol": "crlf"})   # (until: a gap, by default)
            assert st == 200 and got["reply"]["text"] == "ğüş\n" and got["ended"] == "gap", got
            st, got = _api(srv, {"text": "nobody", "timeout_s": 0.3})
            assert (st, got["error"]) == (504, "no_reply") and got["ms"] >= 250, (st, got)
            assert asked[-1] == b"nobody\r", asked
            n = len(asked)
            assert _api(srv, {"text": "W"}, token=VIEW)[0] == 403
            for body in ({}, {"text": ""} | {"eol": "none"}, {"text": "W", "hex": "00"}, {"hex": "0"}, {"base64": "?"},
                         {"text": 5}, {"text": "€"}, {"text": "W", "eol": "x"}, {"text": "W", "until": {}},
                         {"text": "W", "until": {"gap": 5}}, {"text": "W", "until": {"gap_ms": 0}},
                         {"text": "W", "until": {"delimiter": ""}}, {"text": "W", "until": {"delimiter": "\\q"}},
                         {"text": "W", "until": {"length": 0}}, {"text": "W", "until": {"length": 9}, "max_bytes": 5},
                         {"text": "W", "until": {"regex": "(a"}}, {"text": "W", "until": {"regex": "a" * 501}},
                         {"text": "W", "timeout_s": 61}, {"text": "W", "max_bytes": 65537}, {"text": "W", "x": 1},
                         [], b"junk"):
                st, got = _api(srv, body)
                assert st == 400, (body, st, got)
            for mid, code, err, why in (("ro0000000001", 409, "unsupported", "read_only"), ("bus000000001", 409, "unsupported", "modbus"),
                                        ("gone00000001", 409, "port", None), ("nope", 404, "not_found", None)):
                st, got = _api(srv, {"text": "W"}, mid=mid)
                assert (st, got["error"], got.get("reason")) == (code, err, why), (mid, st, got)
            assert len(asked) == n, "a refused question was sent"
            # no job is kept; the history has a session in the token's name
            b = Browser(srv.base)
            b.login("op", PW)
            assert json.loads(b.get("/api/console/jobs?mapping=scale0000001")[2])["jobs"] == []
            end = time.monotonic() + 10
            while time.monotonic() < end:
                rows = json.loads(b.get("/api/history/m-scale0000001/sessions")[2])["sessions"]
                mine = [r for r in rows if r["kind"] == "job"]
                if len(mine) == 6 and all(r.get("close_reason") or r.get("reason") for r in mine):
                    break
                time.sleep(0.2)
            assert len(mine) == 6 and {r["user"] for r in mine} == {"api-token:operator"}, rows
            assert "holds the serial port" not in srv.output(), srv.output()[-800:]
            with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
                audited = [ln for ln in fh if "api_exchange" in ln]
            assert len(audited) == 1 and audited[0].split("\t")[2:] == ["api_exchange", "Scale", "api-token:operator\n"], audited
    finally:
        stop.set()
        os.close(slave)
        os.close(master)
    print("exchange over REST: question and answer in three forms, roles, refusals, records  OK")


def main():
    test_ends()
    test_hold_and_turns()
    test_after_it_was_sent()
    test_open_on_connect()
    test_in_pieces()
    test_server()
    print("\nPASS: POST /mappings/{id}/exchange")


if __name__ == "__main__":
    main()
