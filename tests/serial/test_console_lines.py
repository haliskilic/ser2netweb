"""DTR / RTS switched by hand and named line actions (3.13.0): linesteps.py, the runner's
play_lines, sequences' "line" step, the REST calls and the console's menu.

  - patterns: the examples, the usual form, every refusal; line actions in a mapping's JSON
    and form (kept by an older form, left out when there are none, refused by an edit);
  - play_lines on a stand-in port: both lines in one step, the order and the times, the end
    state after a cancel or a port that fails; refused for a read-only mapping, under
    another's hold, on a closed port, for a line the port uses itself, with an RFC 2217
    client, on a port without the lines; each change in the history;
  - POSIX: set_lines uses one TIOCMSET for both, and a PTY has no lines;
  - a sequence plays the mapping's action or its own pattern;
  - a real server: REST (roles, errors, capture_s, open on connect), the console's menu.

Run: python3 tests/serial/test_console_lines.py
"""
import asyncio
import json
import os
import sys
import time
import types
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port
from tests._slowport import SlowPort, running

from ser2netweb import asyncwait, linesteps
from ser2netweb.config import ConfigError, MappingConfig, line_action
from ser2netweb.engine import bridge, serial_compat
from ser2netweb.engine.bridge import LineRefused, _ClientConn
from ser2netweb.engine.writerhold import WriterHold
from ser2netweb.sequences import exchange as ex
from ser2netweb.sequences import hold as seqhold
from ser2netweb.sequences import jobs
from ser2netweb.sequences import port as seqport
from ser2netweb.sequences.engine import Session, SequenceRun
from ser2netweb.sequences.model import SequenceError, compile_sequence, parse_sequence
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.routes.forms import _build_mapping_dict, _preserve_unmanaged_fields

RESET = "dtr off, rts on, 60 ms, rts off"
TOKENS = {"op": "op-token-" + "o" * 30, "view": "view-token-" + "v" * 30}
PW = "lines-pass-1"


def refused(fn, *args):
    try:
        fn(*args)
    except (ValueError, ConfigError) as e:
        return str(e)
    raise AssertionError(f"taken: {args}")


def test_patterns():
    for name, text in linesteps.PRESETS:
        assert linesteps.to_text(linesteps.parse(text)) == text, name
    got = linesteps.parse("DTR=1 ,rts 0, 20ms,30 ms , BREAK on,5 ms,break off")
    assert linesteps.to_text(got) == "dtr on, rts off, 50 ms, break on, 5 ms, break off", got
    assert linesteps.final(got) == linesteps.LineStep(True, False, False), linesteps.final(got)
    for text, why in (("", "empty"), (None, "empty"), ("dtr up", "is not dtr"), ("dtr on,,dtr off", "is not dtr"), ("dtr on,", "ok"),
                      ("dtr on, dtr off", "twice"), ("break on, 5 ms", "break condition on"),
                      ("50 ms", "no line"), ("dtr on, 10001 ms", "10 seconds"),
                      (", ".join(["dtr on, 1 ms"] * 33), "32 steps"), ("x" * 1001, "longer")):
        if why != "ok":
            assert why in refused(linesteps.parse, text), text
    print("line patterns: parsed, written in one form, refused with the reason  OK")


def _mapping(actions=(), **kw):
    d = {"id": "m1", "name": "M1", "serial": {"port": "/dev/fake", **kw.pop("serial", {})},
         "options": {"line_actions": list(actions)},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": free_port(), **kw}}
    return MappingConfig.from_dict(d)


def test_config():
    a = {"name": "Reset", "steps": RESET, "confirm": False}
    m = _mapping([a])
    m.validate_input()
    assert m.to_dict()["options"]["line_actions"] == [a]
    assert "line_actions" not in _mapping().to_dict()["options"]
    assert line_action(m.options, "RESET").steps == RESET and line_action(m.options, "x") is None
    for bad, why in (([a, dict(a, name="reset")], "Two line actions"), ([{"name": "a:b", "steps": RESET}], "colon"),
                     ([{"name": "", "steps": RESET}], "its name"), ([{"name": "x", "steps": "?"}], "is not dtr"),
                     ([dict(a, name=f"n{i}") for i in range(17)], "at most 16")):
        assert why in refused(_mapping(bad).validate_input), bad
        _mapping(bad).validate()   # (a stored one keeps loading)
    assert _mapping().from_dict({"name": "n", "options": {"line_actions": "junk"}}).options.line_actions == []
    form = {"name": "n", "network_mode": "server", "network_protocol": "raw"}
    got = _build_mapping_dict({**form, "opt_line_actions_shown": "3", "opt_la0_name": " Reset ",
                               "opt_la0_steps": RESET, "opt_la2_name": "B", "opt_la2_steps": "dtr on",
                               "opt_la2_confirm": "on"}, strict=True)["options"]["line_actions"]
    assert got == [a, {"name": "B", "steps": "dtr on", "confirm": True}], got
    edited = MappingConfig.from_dict(_build_mapping_dict(form, strict=False))
    _preserve_unmanaged_fields(edited, m, form)
    assert [x.name for x in edited.options.line_actions] == ["Reset"], "an older peer's edit lost it"
    print("line actions: stored, checked, posted by the form, kept by an older one  OK")


class Recorded:
    """A mapping's history line that keeps its events."""

    def __init__(self):
        self.events = []

    def event(self, what, user="", sid=0, **details):
        self.events.append((what, user, details))

    def __getattr__(self, name):
        return lambda *a, **k: None


def watch(port, monkey=None):
    """The stand-in port's line changes with their times (after the port opened)."""
    seen, cls = [], type(port.serial)
    watched = type("Watched", (cls,), {})

    def setter(self, name, value):
        if name in ("dtr", "rts", "break_condition"):
            if monkey is not None:
                monkey(name, value)
            seen.append((name, value, time.monotonic()))
        cls.__setattr__(self, name, value)
    watched.__setattr__ = setter
    object.__setattr__(port.serial, "__class__", watched)
    return seen


async def opened(port, n=1):
    while port.opens < n:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)


async def why_refused(aw):
    try:
        await aw
    except LineRefused as e:
        return e.code
    return "played"


def test_play():
    async def run():
        port, logs = SlowPort(), []
        async with running(_mapping(), port, logs) as runner:
            await opened(port)
            runner.history = history = Recorded()
            seen = watch(port)
            steps = linesteps.parse("dtr off, rts on, 60 ms, dtr on, rts off, 40 ms, break on, 30 ms, break off")
            await runner.play_lines(steps, "me", user="op", action="Boot")
            assert [s[:2] for s in seen] == [("dtr", False), ("rts", True), ("dtr", True), ("rts", False),
                                             ("break_condition", True), ("break_condition", False)], seen
            # (Windows before 3.13: a clock tick, 16 ms, less at times)
            assert seen[2][2] - seen[1][2] >= 0.04 and seen[4][2] - seen[3][2] >= 0.02, seen
            assert runner.lines() == {"dtr": True, "rts": False}
            whats = [(w, u, d["setting"], d["value"], d["action"]) for w, u, d in history.events]
            assert whats[:2] == [("serial-setting", "op", "dtr", False, "Boot"),
                                 ("serial-setting", "op", "rts", True, "Boot")], whats
            assert len(whats) == 6 and any("DTR / RTS switched (me): Boot" in x for x in logs), logs
            # cancelled in the middle, or a port that fails once: the end state all the same
            task = asyncio.create_task(runner.play_lines(linesteps.parse("rts on, 5000 ms, rts off"), "me"))
            await asyncio.sleep(0.05)
            assert port.serial.rts is True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert port.serial.rts is False, "a cancelled reset holds the board"
            fails = [1]

            def once(name, value):
                if name == "dtr" and fails:
                    fails.pop()
                    raise OSError("EPROTO")
            watch(port, once)
            assert await why_refused(runner.play_lines(
                linesteps.parse("rts on, 10 ms, dtr on, 10 ms, dtr off, rts off"), "me")) == "no_lines"
            assert port.serial.rts is False and port.serial.dtr is False
            # one at a time
            t0 = time.monotonic()
            two = linesteps.parse("rts on, 60 ms, rts off")
            await asyncio.gather(runner.play_lines(two, "a"), runner.play_lines(two, "b"))
            assert time.monotonic() - t0 >= 0.08
            # refusals
            one = linesteps.parse("rts on, 1 ms, rts off")
            hold = WriterHold("a job", "j1")
            assert runner.hold_writers(hold) is None
            assert await why_refused(runner.play_lines(one, "me")) == "busy"
            assert await why_refused(runner.play_lines(one, "job", hold=hold)) == "played"
            runner.release_writers(hold)
            port.serial.__dict__["rtscts"] = True
            assert await why_refused(runner.play_lines(one, "me")) == "in_use"
            assert await why_refused(runner.play_lines(linesteps.parse("dtr on"), "me")) == "played"
            port.serial.__dict__.update(rtscts=False, rs485_mode=object())
            assert await why_refused(runner.play_lines(one, "me")) == "in_use"
            port.serial.__dict__["rs485_mode"] = None
            runner.mapping.network.protocol = "rfc2217"
            client = _ClientConn.__new__(_ClientConn)
            client.__dict__["_closing"] = False
            runner._clients.add(client)
            try:
                assert await why_refused(runner.play_lines(one, "me")) == "rfc2217"
            finally:
                runner._clients.discard(client)
                runner.mapping.network.protocol = "raw"
            runner.mapping.network.read_only = True
            assert await why_refused(runner.play_lines(one, "me")) == "read_only"
            runner.mapping.network.read_only = False
            port.fail(OSError("gone"))
            await asyncio.sleep(0.1)
            assert await why_refused(runner.play_lines(one, "me")) == "port"
            assert runner.lines() == {"dtr": None, "rts": None}
    asyncio.run(run())
    print("play_lines: order, times, the end state in every case, each refusal, the history  OK")


def test_job_during_pattern():
    """A job that takes the port while a pattern plays or a BREAK is on begins after it; what
    waited its turn is refused; so does an RFC 2217 client's session begin after it."""
    async def run():
        port = SlowPort()
        async with running(_mapping(), port, []) as runner:
            await opened(port)
            port.pace(1_000_000)
            seen = watch(port)
            for begin in (lambda: runner.play_lines(linesteps.parse("rts on, 200 ms, rts off"), "me"),
                          lambda: runner.send_break("me", ms=200)):
                seen.clear()
                port.heard.clear()
                first = asyncio.create_task(begin())
                await asyncio.sleep(0.05)
                queued = [asyncio.create_task(why_refused(runner.play_lines(linesteps.parse("dtr off"), "b"))),
                          asyncio.create_task(runner.send_break("c"))]
                await asyncio.sleep(0)
                async with seqport.attach(runner, "sequence X", job="j1") as at:
                    assert first.done() or not seen[-1][1], "the job began on lines that still move"
                    n = len(seen)
                    assert n == 2, seen
                    await at.link.write(b"firmware")
                    await asyncio.sleep(0.05)
                    assert len(seen) == n and bytes(port.heard) == b"firmware", (seen, port.heard)
                await first
                assert [await q for q in queued] == ["busy", False]
            # a caller that gives up while it waits leaves no hold behind
            first = asyncio.create_task(runner.play_lines(linesteps.parse("rts on, 300 ms, rts off"), "me"))
            await asyncio.sleep(0.05)

            async def job():
                async with seqport.attach(runner, "job"):
                    raise AssertionError("began")
            task = asyncio.create_task(job())
            await asyncio.sleep(0.05)
            assert runner.writer_hold is not None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert runner.writer_hold is None and not runner._monitors
            await first
            runner.mapping.network.protocol = "rfc2217"
            first = asyncio.create_task(runner.play_lines(linesteps.parse("rts on, 200 ms, rts off"), "me"))
            await asyncio.sleep(0.05)
            client = types.SimpleNamespace(waits=False, closing=False)
            await runner._line_ready(client)
            assert port.serial.rts is False and not client.waits, "the client's session began in a reset"
            await first
            runner.mapping.network.protocol = "raw"
    asyncio.run(run())
    print("a job or an RFC 2217 session begins after the pattern or BREAK under way  OK")


def test_ended_early():
    """A pattern or BREAK ends at once with its port or its mapping; a job that waits for one
    ends at once when it is stopped, and after its own time; a port opened again plays on."""
    async def run():
        port, logs = SlowPort(), []
        async with running(_mapping(), port, logs) as runner:
            long = linesteps.parse("rts on, 5000 ms, rts off")

            async def quick(aw, within=1.0):
                t0 = time.monotonic()
                got = await aw
                assert time.monotonic() - t0 < within, f"{time.monotonic() - t0:.1f} s"
                return got

            async def job(**kw):
                try:
                    async with seqport.attach(runner, "job", **kw):
                        return "began"
                except (seqport.Busy, seqport.Stopped) as e:
                    return type(e).__name__
            await opened(port)
            # no time left: an idle port is taken all the same
            assert await quick(job(wait_s=0)) == "began" and runner.writer_hold is None
            play = asyncio.create_task(why_refused(runner.play_lines(long, "me")))
            await asyncio.sleep(0.05)
            # a job that is stopped, one whose time is over: no hold is left, the pattern goes on
            stopped = asyncio.Event()
            waiting = asyncio.create_task(job(stopped=stopped))
            await asyncio.sleep(0.05)
            assert runner.writer_hold is not None and not waiting.done()
            stopped.set()
            assert await quick(waiting) == "Stopped" and runner.writer_hold is None
            assert await quick(job(wait_s=0.2)) == "Busy" and runner.writer_hold is None
            assert not play.done() and not runner._monitors
            # the same through the jobs: stopped before it began, and nothing was sent
            js = _jobs(runner, [])
            who = jobs.Who("op", "operator", "op", "127.0.0.1")
            job_ = await js.start_sysrq("m1", "s", who)
            await asyncio.sleep(0.05)
            assert job_.running and runner.writer_hold is not None and not play.done()
            js.stop(job_.id, who)
            assert await quick(js.wait(job_, 5)) and job_.state == "stopped", job_.result
            assert runner.writer_hold is None and not play.done() and not port.waiting
            # the port goes: the pattern ends, and the job that waits for it begins
            waiting = asyncio.create_task(job())
            await asyncio.sleep(0.05)
            opens = port.opens
            port.fail(OSError("unplugged"))
            assert await quick(play) == "port" and await quick(waiting) == "began"
            port.present = True
            await opened(port, opens + 1)
            t0 = time.monotonic()
            await runner.play_lines(linesteps.parse("rts on, 100 ms, rts off"), "me")
            assert time.monotonic() - t0 >= 0.08, "no pause on the port opened again"
            brk = asyncio.create_task(runner.send_break("me", ms=5000))
            await asyncio.sleep(0.05)
            opens = port.opens
            port.fail(OSError("unplugged"))
            assert await quick(brk) is False, "a BREAK cut short counts as sent"
            assert any("cut short" in x for x in logs), logs
            assert not any("BREAK sent" in x for x in logs), logs
            port.present = True
            await opened(port, opens + 1)
            play = asyncio.create_task(why_refused(runner.play_lines(long, "me")))
            await asyncio.sleep(0.05)
            await runner.stop()
            assert await quick(play) == "port", "it outlives its mapping"
    asyncio.run(run())
    print("a pattern ends with its port or mapping, a job's wait with the job  OK")


def _jobs(runner, audits):
    return jobs.Jobs(types.SimpleNamespace(
        config=types.SimpleNamespace(get_mapping=lambda mid: runner.mapping),
        supervisor=types.SimpleNamespace(get_runner=lambda mid: runner),
        audit=lambda *a, **kw: audits.append(a), log=print))


def test_stopping():
    """The mapping stops during a pattern: the lines get their end state while the port is still
    open (also with Python 3.10's wait_for), and what waited for the pattern ends with the
    mapping: a job, an exchange, another feature's hold, an RFC 2217 session."""
    who = jobs.Who("op", "operator", "op", "127.0.0.1")

    async def run(protocol):
        port = SlowPort()
        async with running(_mapping(protocol=protocol), port, []) as runner:
            await opened(port)
            closed_with = []
            close = port.writer.abort

            def closing():
                closed_with.append((port.serial.rts, port.serial.break_condition))
                close()
            port.writer.abort = port.writer.close = closing
            play = asyncio.create_task(why_refused(runner.play_lines(
                linesteps.parse("rts on, break on, 3000 ms, rts off, break off"), "me")))
            await asyncio.sleep(0.05)
            waiting, client, js = [], None, _jobs(runner, [])
            if protocol == "rfc2217":
                client = await asyncio.open_connection("127.0.0.1", runner.mapping.network.port)
                await asyncio.sleep(0.1)
                assert [c.waits for c in runner._clients] == [True]
            else:
                seq = _sequence({"type": "wait", "text": "login:", "timeout_s": 6})
                job = await js.start_sequence("m1", seq, {}, who)

                async def another():
                    async with seqhold.held(runner, "replay"):
                        return "began"
                waiting = [asyncio.create_task(js.wait(job, 10))]
                await asyncio.sleep(0.05)
                assert runner.writer_hold is not None
                # (a hold lets one wait at a time: the exchange and the replay wait on their own)
                runner._hold = None
                waiting.append(asyncio.create_task(ex.exchange(runner, b"?", ex.Until(), 6, 100, who, "utf-8")))
                await asyncio.sleep(0.05)
                runner._hold = None
                waiting.append(asyncio.create_task(another()))
                await asyncio.sleep(0.05)
            t0 = time.monotonic()
            with mock.patch.object(bridge, "make_session", side_effect=AssertionError("a session began")) as made:
                await runner.stop()
                got = await asyncio.gather(*waiting, return_exceptions=True)
                await asyncio.sleep(0.05)
            assert time.monotonic() - t0 < 1.5 and await play == "port", time.monotonic() - t0
            assert closed_with and closed_with[0] == (False, False), f"closed in a reset: {closed_with}"
            assert not made.called and not runner._monitors and runner.writer_hold is None
            assert port.serial.rts is False and not port.waiting
            if client is not None:
                client[1].close()
            else:
                assert (job.state, job.result["reason"]) == ("failed", "mapping_stopped"), job.result
                assert [type(g) for g in got[1:]] == [seqport.Gone] * 2, got
            assert runner.stopping
    for fixed in (True, False):
        with mock.patch.object(asyncwait, "_FIXED", fixed and asyncwait._FIXED):
            asyncio.run(run("raw"))
            asyncio.run(run("rfc2217"))
    print("a mapping that stops during a pattern: the end state, and nothing begins on it  OK")


def test_sysrq_told():
    """start_sysrq's on_break: as the BREAK goes on the line, once, whatever comes after."""
    who = jobs.Who("op", "operator", "op", "127.0.0.1")

    async def run():
        port = SlowPort()
        async with running(_mapping(), port, []) as runner:
            await opened(port)
            port.pace(1_000_000)
            js, told = _jobs(runner, []), []

            async def start(ms):
                told.clear()
                return await js.start_sysrq("m1", "b", who, ms=ms, on_break=lambda j: told.append(
                    (j.id, port.serial.break_condition)))
            job = await start(60)
            assert await js.wait(job, 5) and job.state == "done" and told == [(job.id, True)], (job.result, told)
            await asyncio.sleep(0.1)
            assert bytes(port.heard) == b"b"
            job = await start(3000)
            await asyncio.sleep(0.2)
            assert told == [(job.id, True)], "only told after the BREAK"
            js.stop(job.id, who)
            assert await js.wait(job, 1) and job.state == "stopped" and len(told) == 1, job.result
            assert port.serial.break_condition is False and bytes(port.heard) == b"b"
            job = await start(3000)
            await asyncio.sleep(0.2)
            port.fail(OSError("unplugged"))
            assert await js.wait(job, 1) and job.result["reason"] == "port" and len(told) == 1, job.result
            assert "cut short" in job.result["detail"], job.result
    asyncio.run(run())
    print("a SysRq job says when its BREAK is on the line, once  OK")


def test_ioctl():
    if not hasattr(os, "openpty"):
        print("SKIP: no pseudo-terminals on this platform")
        return
    import fcntl
    import struct
    import termios
    from unittest import mock
    master, slave = os.openpty()
    try:
        ser = types.SimpleNamespace(fd=slave, _dtr_state=True, _rts_state=True, dtr=True, rts=True)
        assert serial_compat.read_lines(ser) == {"dtr": None, "rts": None}, "a PTY has no lines"
        try:
            serial_compat.set_lines(ser, True, False)
            raise AssertionError("a PTY's lines were switched")
        except OSError:
            pass
        calls, bits = [], [termios.TIOCM_RTS | termios.TIOCM_CTS]

        def ioctl(fd, op, arg):
            calls.append(op)
            if op == termios.TIOCMSET:
                bits[0] = struct.unpack("I", arg)[0]
            return struct.pack("I", bits[0])
        with mock.patch.object(fcntl, "ioctl", ioctl):
            serial_compat.set_lines(ser, True, False)
            assert calls == [termios.TIOCMGET, termios.TIOCMSET], calls
            assert bits == [termios.TIOCM_DTR | termios.TIOCM_CTS], bits
            assert serial_compat.read_lines(ser) == {"dtr": True, "rts": False}
    finally:
        os.close(master)
        os.close(slave)
    print("set_lines: DTR and RTS in one ioctl; a PTY has none  OK")


def _sequence(*steps):
    return parse_sequence({"name": "s", "steps": list(steps)})


def test_sequence_step():
    s = _sequence({"type": "line", "action": "Reset"}, {"type": "line", "set": "DTR on,5ms,dtr off", "note": "n"})
    assert s.to_dict()["steps"] == [{"type": "line", "action": "Reset"},
                                    {"type": "line", "set": "dtr on, 5 ms, dtr off", "note": "n"}]
    for bad in ({}, {"action": "a", "set": "dtr on"}, {"set": "junk"}, {"action": "a", "ms": 5}):
        try:
            _sequence({"type": "line", **bad})
        except SequenceError:
            continue
        raise AssertionError(bad)

    async def run():
        port = SlowPort()
        async with running(_mapping([{"name": "Reset", "steps": RESET}]), port, []) as runner:
            await opened(port)
            seen = watch(port)

            async def play(seq):
                async with seqport.attach(runner, "job") as at:
                    return await SequenceRun(Session(at.link, at.inbox), compile_sequence(seq, {})).run()
            res = await play(s)
            assert res.state == "done", res.to_dict()
            assert [x[:2] for x in seen] == [("dtr", False), ("rts", True), ("rts", False),
                                             ("dtr", True), ("dtr", False)], seen
            res = await play(_sequence({"type": "line", "action": "Nope"}))
            assert res.state == "failed" and "no line action" in res.detail, res.to_dict()
    asyncio.run(run())
    print("sequences: a line step plays the mapping's action or its own pattern  OK")


def _api(srv, method, path, body=None, token="op"):
    req = urllib.request.Request(srv.base + "/api/v1" + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {TOKENS[token]}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_server():
    if not hasattr(os, "openpty"):
        print("SKIP: no pseudo-terminals on this platform")
        return
    master, slave = os.openpty()

    def mapping(mid, name, port, **network):
        return {"id": mid, "name": name, "serial": {"port": port},
                "options": {"line_actions": [{"name": "Reset <b>", "steps": RESET},
                                             {"name": "Quiet", "steps": "rts on", "confirm": False}]},
                "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                            "port": free_port(), **network}}
    maps = [mapping("lines0000001", "Board", os.ttyname(slave)),
            mapping("ro0000000001", "Tap", "/dev/ttyNOPE-ro", read_only=True),
            mapping("gone00000001", "Gone", "/dev/ttyNOPE-gone"),
            mapping("bus000000001", "Bus", "/dev/ttyNOPE-bus", protocol="modbus")]
    users = [{"username": n, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for n, r in (("admin", "admin"), ("oper", "operator"), ("view", "viewer"))]
    conf = {"users": users, "mappings": maps,
            "api_tokens": [{"id": f"{n:016x}", "name": k, "sha256": hash_token(v), "created": 1,
                            "role": "operator" if k == "op" else "viewer"} for n, (k, v) in enumerate(TOKENS.items(), 1)]}
    try:
        with Server(conf) as srv:
            end = time.monotonic() + 15
            while "serial open: " + os.ttyname(slave) not in srv.output() and time.monotonic() < end:
                time.sleep(0.1)
            m = "/mappings/lines0000001/lines"
            st, got = _api(srv, "GET", m, token="view")
            assert st == 200 and got == {"dtr": None, "rts": None, "open": True,
                                         "actions": ["Reset <b>", "Quiet"]}, (st, got)
            assert _api(srv, "POST", m, {"dtr": True}, token="view")[0] == 403
            for body, code, err in (({}, 400, "validation"), ({"dtr": 1}, 400, "validation"),
                                    ({"dtr": True, "pulse": "rts"}, 400, "validation"),
                                    ({"pulse": "cts"}, 400, "validation"), ({"steps": "x"}, 400, "validation"),
                                    ({"rts": True, "ms": 5}, 400, "validation"),
                                    ({"rts": True, "capture_s": 31}, 400, "validation"),
                                    ({"action": "Nope"}, 404, "no_action"),
                                    # (a PTY has no such lines)
                                    ({"action": "reset <B>"}, 409, "no_lines"), ({"pulse": "dtr"}, 409, "no_lines")):
                st, got = _api(srv, "POST", m, body)
                assert (st, got["error"]) == (code, err), (body, st, got)
            for mid, err, why in (("ro0000000001", "unsupported", "read_only"), ("bus000000001", "unsupported", "modbus"),
                                  ("gone00000001", "port", None), ("nope00000001", "not_found", None)):
                st, got = _api(srv, "POST", f"/mappings/{mid}/lines", {"rts": True})
                assert (got["error"], got.get("reason")) == (err, why), (mid, st, got)
            # the console's menu
            op, view = Browser(srv.base), Browser(srv.base)
            op.login("oper", PW)
            view.login("view", PW)
            page = op.get("/api/mappings/lines0000001/console-view")[2]
            assert 'id="console-lines"' in page and "Reset &lt;b&gt;" in page, page[:1500]
            for b, mid in ((view, "lines0000001"), (op, "ro0000000001")):
                assert 'id="console-lines"' not in b.get(f"/api/mappings/{mid}/console-view")[2]
            assert view.get("/api/mappings/lines0000001/lines")[0] == 403
            st, _h, menu = op.get("/api/mappings/lines0000001/lines")
            assert menu.count("hx-confirm=") == 1, "only an action marked so asks first"
            assert st == 200 and "DTR: unknown" in menu and 'value="Quiet"' in menu, menu
            for fields, code, text in (({"rts": "on"}, 409, "no DTR / RTS lines"), ({"rts": "maybe"}, 400, "Nothing was"),
                                       ({"action": "Gone"}, 404, "any more"), ({}, 400, "Nothing was")):
                st, _h, said = op.post("/api/mappings/lines0000001/lines", fields, htmx=True)
                assert st == code and text in said, (fields, st, said)
            assert op.post("/api/mappings/ro0000000001/lines", {"rts": "on"}, htmx=True)[0] == 400
            with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
                assert "mapping_lines" not in fh.read(), "what was not switched is audited"
    finally:
        os.close(master)
        os.close(slave)
    print("REST and the console's menu: roles, refusals, actions  OK")


def test_rest_plays():
    """The REST call on a stand-in port: what it switches, answers, records and captures; a
    client that hangs up; open on connect."""
    from ser2netweb.web.routes.line_calls import LineCalls

    async def call(calls, body, gone=False):
        raw = json.dumps(body).encode()

        async def as_json():
            return body

        async def as_body():
            return raw

        async def is_gone():
            return gone
        req = types.SimpleNamespace(path_params={"mid": "m1"}, json=as_json, body=as_body, is_disconnected=is_gone,
                                    state=types.SimpleNamespace(), client=types.SimpleNamespace(host="10.0.0.9"),
                                    headers={}, cookies={}, scope={"type": "http", "path": "/api/v1/mappings/m1/lines", "root_path": ""},
                                    url=types.SimpleNamespace(path="/api/v1/mappings/m1/lines"))
        r = await calls.lines_post(req)
        return r.status_code, json.loads(r.body)

    async def run():
        port, audits, logs = SlowPort(), [], []
        m = _mapping([{"name": "Reset", "steps": RESET}], open_on_connect=True, port_linger_s=0.1)
        async with running(m, port, logs) as runner:
            state = types.SimpleNamespace(
                config=types.SimpleNamespace(get_mapping=lambda mid: m, admin_ui=None),
                supervisor=types.SimpleNamespace(get_runner=lambda mid: runner),
                audit=lambda *a, **k: audits.append(a))
            calls = LineCalls(state)
            assert port.opens == 0

            async def device():
                await opened(port)
                port.serial.rts = port.serial.dtr = False
                await asyncio.sleep(0.15)
                port.say(b"boot\xff\r\n")
            talk = asyncio.create_task(device())
            st, got = await call(calls, {"action": "Reset", "capture_s": 0.6})
            await talk
            assert st == 200 and got["action"] == "Reset" and port.opens == 1, (st, got)
            assert got["captured"] == {"hex": "62 6f 6f 74 ff 0d 0a", "base64": "Ym9vdP8NCg==", "text": "boot\ufffd\r\n",
                                       "bytes": 7, "dropped": 0}, got
            assert audits == [("10.0.0.9", "api_mapping_lines", "M1: Reset")], audits
            st, got = await call(calls, {"rts": True})
            assert (st, got["rts"]) == (200, True), got
            seen = watch(port)
            st, got = await call(calls, {"pulse": "rts", "ms": 30})   # (the other state, then back)
            assert [s[:2] for s in seen] == [("rts", False), ("rts", True)], (seen, st, got, port.opens, logs)
            # two pulses at once: the line ends as it was
            for first in (True, False):
                port.serial.rts = first
                await asyncio.gather(call(calls, {"pulse": "rts", "ms": 40}), call(calls, {"pulse": "rts", "ms": 40}))
                assert port.serial.rts is first, "overlapping pulses left the line inverted"
            # a client that hangs up, and a port that goes away, after the first change: recorded
            audits.clear()
            st, got = await call(calls, {"steps": "dtr on, 5000 ms, dtr off"}, gone=True)
            assert st == 499 and port.serial.dtr is False, (st, got)
            assert [a[2] for a in audits] == ["M1: dtr on, 5000 ms, dtr off"], audits
            t0 = time.monotonic()
            st, got = await call(calls, {"rts": False, "capture_s": 20}, gone=True)
            assert st == 499 and time.monotonic() - t0 < 5, (st, got)
            assert calls.waiting == 0 and not runner._monitors
            audits.clear()

            def no_rts(name, value):
                if name == "rts":
                    raise OSError("EPROTO")
            port.serial.dtr = True
            watch(port, no_rts)
            st, got = await call(calls, {"dtr": False, "rts": True})
            assert (st, got["error"]) == (409, "no_lines") and len(audits) == 1, "half a change is recorded"
            watch(port)
            audits.clear()
            task = asyncio.create_task(call(calls, {"steps": "dtr on, 300 ms, dtr off"}))
            await asyncio.sleep(0.15)
            port.fail(OSError("unplugged"))
            st, got = await task
            assert (st, got["error"]) == (409, "port") and len(audits) == 1, (st, got, audits)
    asyncio.run(run())
    print("REST: an action, a pulse, what the device sent after it, a client that hangs up  OK")


def main():
    test_patterns()
    test_config()
    test_play()
    test_job_during_pattern()
    test_ended_early()
    test_stopping()
    test_sysrq_told()
    test_ioctl()
    test_sequence_step()
    test_rest_plays()
    test_server()
    print("\nPASS: DTR / RTS lines and line actions")


if __name__ == "__main__":
    main()
