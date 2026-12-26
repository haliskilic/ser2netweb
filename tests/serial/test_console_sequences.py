"""The console's sequences (ser2netweb/sequences/): the model, the step engine against a
U-Boot-like device, and the exclusive-writer hold on a real runner.

  * model: commands and sequences read from JSON with the part that is wrong named,
    parameters ({name}: kinds, defaults, patterns, no control characters, regex-escaped
    in a regex), compiled with the console encoding, the preview;
  * engine against a U-Boot simulator: "Hit any key to stop autoboot" caught and a key
    sent, setenv / printenv at "=> ", a verify, the echo check (a device that drops
    characters: erased and sent once more, then the step fails), character pacing (a
    device with a 4-byte input buffer loses characters without it; with it every one
    arrives, the pauses measured), timeouts, error patterns, stopping, the transcript;
  * the writer hold on a MappingRunner (tests/_device.py's device): a TCP client's bytes
    are discarded and counted while a job writes alone, the client keeps receiving the
    device's output; a BREAK is refused; an RFC 2217 SET-BAUDRATE is answered with the
    baud rate as it is and not applied; MQTT writes are refused with an error result;
    a second hold is refused (Busy); the close string and an RFC 2217 client's settings
    put back wait for the hold to end (and its last bytes to leave the port).

Run: python3 tests/serial/test_console_sequences.py
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import tempfile
import types
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests._device import FakeDevice, read_for, running, until
from tests.serial.test_protocol_commands import pump, runner_with_port, sb

from ser2netweb import i18n
from ser2netweb.config import MappingConfig
from ser2netweb.engine import bridge
from ser2netweb.history.capture import Session as LineSession
from ser2netweb.sequences import engine, hold, jobs, library, model, store
from ser2netweb.sequences.model import SequenceError
from ser2netweb.sequences.port import Busy, Gone, attach, unsupported_code


# ------------------------------------------------------------------ the model
def test_model():
    seq = model.parse_sequence({
        "name": "ip", "params": [{"name": "ip", "kind": "ipv4"},
                                 {"name": "n", "kind": "integer", "default": "3"},
                                 {"name": "mode", "kind": "choice", "choices": ["a", "b"]},
                                 {"name": "tag", "pattern": "[a-z]{2}\\d"}],
        "steps": [{"type": "send", "text": "setenv ipaddr {ip}; echo {n} {mode} {tag}"},
                  {"type": "wait", "regex": "ip={ip}\\s+\\d{2}"},
                  {"type": "send", "hex": "1b {n}"},
                  {"type": "send", "key": "ctrl-c"}, {"type": "send", "key": "break"},
                  {"type": "delay", "seconds": 0.5}, {"type": "send", "text": ""}]})
    values = model.resolve_params(seq, {"ip": "10.0.0.2", "mode": "b", "tag": "ab1"})
    assert values == {"ip": "10.0.0.2", "n": "3", "mode": "b", "tag": "ab1"}, values
    acts = model.compile_sequence(seq, {**values, "n": "33"})
    assert acts[0].lines == [b"setenv ipaddr 10.0.0.2; echo 33 b ab1"] and acts[0].eol == b"\r"
    # in a regex a value is literal ("." escaped); a quantifier {2} stays a quantifier
    assert acts[1].regex == "ip=10\\.0\\.0\\.2\\s+\\d{2}", acts[1].regex
    assert acts[2].data == b"\x1b\x33" and acts[3].data == b"\x03" and acts[4].brk
    assert acts[6].lines == [b""] and acts[6].preview()["bytes"] == "0d"
    for bad, where in ((({"ip": "10.0.0.300", "mode": "a", "tag": "ab1"}), "params.ip"),
                       ({"ip": "1.2.3.4", "mode": "c", "tag": "ab1"}, "params.mode"),
                       ({"ip": "1.2.3.4\r\nreset", "mode": "a", "tag": "ab1"}, "params.ip"),
                       ({"ip": "1.2.3.4", "mode": "a", "tag": "ab1", "x": "1"}, "params"),
                       ({"mode": "a", "tag": "ab1"}, "params.ip")):
        try:
            model.resolve_params(seq, bad)
            raise AssertionError(f"accepted {bad}")
        except SequenceError as e:
            assert e.path == where, (bad, e.path, e)
    # a parameter's own pattern is not matched here (in the regex worker: test_console_regex)
    assert model.pattern_checks(seq, values) == [("tag", "[a-z]{2}\\d", "ab1")]
    # the text value of a parameter can't carry a second command: no control characters
    text = model.Param("v")
    for value in ("a\nb", "a\rb", "a\x03"):
        try:
            model.check_value(text, value)
            raise AssertionError(value)
        except SequenceError:
            pass
    for raw, path in (({"name": "x", "steps": []}, "steps"),
                      ({"name": "x", "steps": [{"type": "jump"}]}, "steps[0].type"),
                      ({"name": "x", "steps": [{"type": "send", "text": "a", "hex": "01"}]},
                       "steps[0]"),
                      ({"name": "x", "steps": [{"type": "wait", "regex": "a" * 4000}] * 17},
                       "sequence"),
                      ({"name": "x", "steps": [{"type": "send", "text": "{nope}"}]},
                       "steps[0].text"),
                      ({"name": "x", "steps": [{"type": "wait", "text": "a",
                                                "timeout_s": 0}]}, "steps[0].timeout_s"),
                      ({"name": "x", "steps": [{"type": "send", "key": "ctrl-9"}]},
                       "steps[0].key"),
                      ({"name": "x", "bogus": 1, "steps": [{"type": "delay", "seconds": 1}]},
                       "sequence")):
        try:
            model.parse_sequence(raw)
            raise AssertionError(f"accepted {raw}")
        except SequenceError as e:
            assert e.path == path, (raw, e.path, str(e))
    cmd = model.parse_command({"name": "reset", "text": "reset", "repeat_s": 2})
    assert cmd.repeat_s == 2 and model.parse_item({"kind": "command", "name": "c",
                                                   "key": "ctrl-c"}).key == "ctrl-c"
    for raw in ({"name": "b", "key": "break", "repeat_s": 1}, {"name": "p", "text": "{x}"},
                {"name": "r", "text": "x", "repeat_s": 0.01}):
        try:
            model.parse_command(raw)
            raise AssertionError(raw)
        except SequenceError:
            pass
    # the console encoding: a character it lacks can't be sent
    tr = model.parse_sequence({"name": "t", "steps": [{"type": "send", "text": "şğ"}]})
    assert model.compile_sequence(tr, {}, "cp1254")[0].lines == ["şğ".encode("cp1254")]
    try:
        model.compile_sequence(tr, {}, "cp437")
        raise AssertionError("cp437 has no ş")
    except SequenceError as e:
        assert "cp437" in str(e)
    # half a surrogate pair (an emoji cut in two) is refused with its place, not a crash later
    for raw, path in (({"name": "x\ud83d", "text": "a"}, "name"),
                      ({"name": "x", "text": "a\udc00"}, "text"),
                      ({"name": "x", "params": [{"name": "p", "kind": "choice",
                                                 "choices": ["\ud83d"]}],
                        "steps": [{"type": "delay", "seconds": 0}]}, "params[0].choices")):
        try:
            model.parse_item(raw)
            raise AssertionError(ascii(raw))
        except SequenceError as e:
            assert e.path == path, (ascii(raw), e.path)
    try:
        model.check_value(text, "\ud83d")
        raise AssertionError("half a character as a value")
    except SequenceError as e:
        assert e.path == "params.v"
    # what the values add to a sequence is bounded, per step and in all; without values a
    # sequence of any allowed length compiles
    wide = {"name": "w", "params": [{"name": "a"}], "steps": [
        {"type": "send", "text": "{a}" * 1365}]}
    for steps, value, path in ((1, "x" * 256, "steps[0].text"), (400, "x" * 16, "steps[")):
        big = model.parse_sequence(dict(wide, steps=wide["steps"] * steps))
        try:
            model.compile_sequence(big, {"a": value})
            raise AssertionError(f"{steps} steps with {len(value)} characters filled in")
        except SequenceError as e:
            assert e.path.startswith(path) and "values" in e.message, e
    plain = model.parse_sequence({"name": "p", "steps": [{"type": "send", "text": "x" * 4096}]
                                  * model.STEPS_MAX})
    assert len(model.compile_sequence(plain, {})) == model.STEPS_MAX
    # round trip: what to_dict gives reads back the same
    assert model.parse_sequence(seq.to_dict()).to_dict() == seq.to_dict()
    print("model: JSON read with the wrong part named, parameters (kinds, defaults, patterns, "
          "no control characters, literal in a regex), encodings, round trip  OK")


# ------------------------------------------------------------------ a U-Boot simulator
class UBoot:
    """An engine.Link to a simulated U-Boot: a banner, the autoboot countdown (a key stops
    it, else "Starting kernel ..."), then "=> " with echo, setenv / printenv / saveenv /
    version. `rx_buffer`: what one write may hold before the rest is lost (a UART without
    flow control); `drop`: drop every n-th character; `drop_once`: drop only in the first
    `drop_once` characters."""

    def __init__(self, inbox, *, countdown=3, tick=0.05, rx_buffer=0, drop=0, drop_once=0):
        self.inbox, self.countdown, self.tick = inbox, countdown, tick
        self.rx_buffer, self.drop, self.drop_once = rx_buffer, drop, drop_once
        self.prompt = False
        self.line = b""
        self.env = {"bootdelay": "3"}
        self.n = 0
        self.arrivals: list[float] = []
        self.received = bytearray()
        self.breaks = 0
        self.task = None

    def boot(self):
        self.task = asyncio.ensure_future(self._boot())

    async def _boot(self):
        self.inbox.feed(b"\r\nU-Boot 2024.01 (Jan 08 2024 - 10:00:00 +0000)\r\n\r\nDRAM:  512 MiB\r\n")
        await asyncio.sleep(self.tick)
        self.inbox.feed(f"Hit any key to stop autoboot: {self.countdown} ".encode())
        for n in range(self.countdown - 1, -1, -1):
            await asyncio.sleep(self.tick * 4)
            if self.prompt:
                return
            self.inbox.feed(f"\b\b{n} ".encode())
        self.inbox.feed(b"\r\nStarting kernel ...\r\n")

    def out(self, data: bytes):
        self.inbox.feed(data)

    async def write(self, data: bytes):
        await asyncio.sleep(0)
        if self.rx_buffer and len(data) > self.rx_buffer:
            data = data[:self.rx_buffer]
        for b in data:
            self.n += 1
            self.arrivals.append(time.perf_counter())
            if self.drop and self.n % self.drop == 0:
                continue
            if self.drop_once and self.n == self.drop_once:
                continue
            self.received.append(b)
            c = bytes([b])
            if not self.prompt:
                self.prompt = True
                self.out(b"\r\n=> ")
                continue
            if c == b"\r":
                self.out(b"\r\n")
                self.run(self.line.decode("utf-8", "replace"))
                self.line = b""
            elif c == b"\x03":
                self.line = b""
                self.out(b"<INTERRUPT>\r\n=> ")
            elif c in (b"\b", b"\x7f"):
                if self.line:
                    self.line = self.line[:-1]
                    self.out(b"\b \b")
            else:
                self.line += c
                self.out(c)

    def run(self, line: str):
        parts = line.split()
        if not parts:
            pass
        elif parts[0] == "setenv":
            if len(parts) > 2:
                self.env[parts[1]] = " ".join(parts[2:])
            else:
                self.env.pop(parts[1], None)
        elif parts[0] == "printenv":
            if parts[1] in self.env:
                self.out(f"{parts[1]}={self.env[parts[1]]}\r\n".encode())
            else:
                self.out(f"## Error: \"{parts[1]}\" not defined\r\n".encode())
        elif parts[0] == "saveenv":
            self.out(b"Saving Environment to MMC... Writing to MMC(0)... OK\r\n")
        elif parts[0] == "version":
            self.out(b"U-Boot 2024.01 (Jan 08 2024 - 10:00:00 +0000)\r\n")
        else:
            self.out(f"Unknown command '{parts[0]}' - try 'help'\r\n".encode())
        self.out(b"=> ")

    async def send_break(self):
        self.breaks += 1


UBOOT_SEQ = {
    "name": "Set the IP address", "echo": True,
    "errors": [{"text": "Unknown command"}, {"regex": "## Error: .*"}],
    "params": [{"name": "ipaddr", "label": "IP address", "kind": "ipv4"},
               {"name": "serverip", "kind": "ipv4", "default": "10.0.0.1"}],
    "steps": [
        {"type": "wait", "text": "Hit any key to stop autoboot", "timeout_s": 5},
        {"type": "send", "key": "space"},
        {"type": "wait", "text": "=> ", "timeout_s": 2},
        {"type": "send", "text": "setenv ipaddr {ipaddr}"},
        {"type": "wait", "text": "=> "},
        {"type": "send", "text": "setenv serverip {serverip}"},
        {"type": "wait", "text": "=> "},
        {"type": "send", "text": "printenv ipaddr"},
        {"type": "verify", "regex": "^ipaddr={ipaddr}\\r?$".replace("^", "(?m)^"),
         "timeout_s": 2},
        {"type": "wait", "text": "=> "},
        {"type": "send", "text": "saveenv"},
        {"type": "verify", "text": "OK", "timeout_s": 2, "note": "saved"}]}


def session_on(dev_factory, seq, **opts):
    inbox = engine.Inbox()
    dev = dev_factory(inbox)
    transcript = engine.Transcript()
    inbox.on_text = lambda text: transcript.add("received", text)
    options = engine.Options(char_delay=seq.char_delay_ms / 1000,
                             line_delay=seq.line_delay_ms / 1000,
                             echo_timeout=opts.get("echo_timeout", seq.echo_timeout_s))
    s = engine.Session(dev, inbox, options=options, errors=model.compile_errors(seq),
                       transcript=transcript)
    return dev, s


async def run_seq(raw, values=None, dev_factory=None, boot=True, **opts):
    seq = model.parse_sequence(raw)
    acts = model.compile_sequence(seq, model.resolve_params(seq, values or {}))
    dev, s = session_on(dev_factory or (lambda inbox: UBoot(inbox)), seq, **opts)
    if boot:
        dev.boot()
    run = engine.SequenceRun(s, acts)
    res = await asyncio.wait_for(run.run(), 30)
    return dev, s, res


async def _uboot():
    dev, s, res = await run_seq(UBOOT_SEQ, {"ipaddr": "192.168.7.20"})
    assert res.state == "done", (res.reason, res.detail, s.transcript.render())
    assert dev.env["ipaddr"] == "192.168.7.20" and dev.env["serverip"] == "10.0.0.1", dev.env
    assert [st.state for st in res.steps] == ["ok"] * len(res.steps)
    text = s.transcript.render("# test")
    assert "Hit any key to stop autoboot" in text and ">> setenv ipaddr 192.168.7.20⏎" in text
    assert "-- step 12: verify “OK” (saved)" in text, text
    # the autoboot ran out before the wait: the next wait times out at its step
    dev, s, res = await run_seq({"name": "late", "steps": [
        {"type": "wait", "text": "=> ", "timeout_s": 1.5}]})
    assert res.state == "failed" and res.reason == "timeout" and res.step == 0, res.to_dict()
    assert "“=> ” did not come within 1.5 s" in res.detail
    print("engine: a U-Boot-like device: autoboot caught with a key, setenv / printenv / "
          "verify / saveenv at its prompt, the transcript; a missed prompt times out  OK")


async def _errors_and_verify():
    # an error pattern ends the run at the step running when it comes
    raw = dict(UBOOT_SEQ, steps=UBOOT_SEQ["steps"][:3] + [
        {"type": "send", "text": "setenv_typo x"}, {"type": "wait", "text": "never",
                                                    "timeout_s": 5}])
    dev, s, res = await run_seq(raw, {"ipaddr": "10.0.0.5"})
    assert res.state == "failed" and res.reason == "error_pattern", res.to_dict()
    assert "Unknown command" in res.detail and res.step in (3, 4), res.to_dict()
    assert [st.state for st in res.steps[res.step + 1:]] == ["skipped"] * (4 - res.step)
    # a regex error pattern
    raw = dict(UBOOT_SEQ, steps=UBOOT_SEQ["steps"][:3] + [
        {"type": "send", "text": "printenv nothere"}, {"type": "wait", "text": "=> "},
        {"type": "delay", "seconds": 3}])
    dev, s, res = await run_seq(raw, {"ipaddr": "10.0.0.5"})
    assert res.reason == "error_pattern" and "## Error: \"nothere\" not defined" in res.detail, \
        res.to_dict()
    # verify: the text must be in the output since the last send
    raw = dict(UBOOT_SEQ, errors=[], steps=UBOOT_SEQ["steps"][:3] + [
        {"type": "send", "text": "printenv bootdelay"},
        {"type": "verify", "text": "bootdelay=5", "timeout_s": 0.5}])
    dev, s, res = await run_seq(raw, {"ipaddr": "10.0.0.5"})
    assert res.state == "failed" and res.reason == "verify" and res.step == 4, res.to_dict()
    print("engine: error patterns (text and regex) end the run at the step running, the rest "
          "skipped; a verify that does not find its text fails  OK")


async def _echo_check():
    base = UBOOT_SEQ["steps"][:3]
    raw = {"name": "echo", "echo": True, "steps": base + [
        {"type": "send", "text": "setenv bootcmd run distro"}, {"type": "wait", "text": "=> "}]}
    # a character lost once: the line is erased, sent again, and runs as sent
    dev, s, res = await run_seq(raw, dev_factory=lambda inbox: UBoot(inbox, drop_once=10),
                                echo_timeout=0.3)
    assert res.state == "done", (res.to_dict(), s.transcript.render())
    assert dev.env.get("bootcmd") == "run distro", dev.env
    assert "erased, sending it again" in s.transcript.render()
    # characters lost every time: the step fails, and its line ending never went out
    dev, s, res = await run_seq(raw, dev_factory=lambda inbox: UBoot(inbox, drop=7),
                                echo_timeout=0.3)
    assert res.state == "failed" and res.reason == "echo" and res.step == 3, res.to_dict()
    assert "bootcmd" not in dev.env, "nothing ran: the line ending was not sent"
    # a wrong echo with a log line in it: only what was typed is erased, not the log line
    line = "setenv bootcmd run distro"

    class Logger(UBoot):
        async def write(self, data):
            if b"\b" not in data and self.prompt and data.startswith(b"s"):
                self.out(b"\r\n[   12.345] usb 1-1: new high-speed USB device " + b"x" * 400)
            await super().write(data)

    dev, s, res = await run_seq(raw, dev_factory=lambda inbox: Logger(inbox), echo_timeout=0.3)
    assert res.reason == "echo", res.to_dict()
    assert dev.received.count(b"\b") == 2 * len(line), dev.received.count(b"\b")
    print("engine: echo check: a wrong echo is erased and the line sent once more; wrong "
          "again, the step fails before the command runs; only what was typed is erased  OK")


async def _pacing():
    steps = UBOOT_SEQ["steps"][:3] + [{"type": "send", "text": "setenv bootargs console=ttyS0"},
                                      {"type": "wait", "text": "=> "}]
    # a device with a 4-byte input buffer: one write of the line loses most of it
    dev, s, res = await run_seq({"name": "fast", "steps": steps},
                                dev_factory=lambda inbox: UBoot(inbox, rx_buffer=4))
    assert dev.env.get("bootargs") != "console=ttyS0", dev.env
    # paced a character at a time it all arrives; the pauses are kept
    dev, s, res = await run_seq({"name": "paced", "char_delay_ms": 3, "line_delay_ms": 50,
                                 "steps": steps},
                                dev_factory=lambda inbox: UBoot(inbox, rx_buffer=4))
    assert res.state == "done" and dev.env.get("bootargs") == "console=ttyS0", \
        (res.to_dict(), dev.env)
    line = dev.arrivals[-len("setenv bootargs console=ttyS0\r"):]
    gaps = [b - a for a, b in zip(line, line[1:])]
    # (the event loop's timers on Windows before Python 3.13 run on a 15.6 ms clock, which
    # can end a 3 ms pause at once: there only every character arriving is checked)
    assert min(gaps) >= 0.0025 or sys.platform == "win32", min(gaps)
    print(f"engine: character pacing: a 4-byte device buffer loses an unpaced line, a paced "
          f"one arrives whole (smallest gap {min(gaps) * 1000:.1f} ms)  OK")


async def _stop_and_closed():
    raw = {"name": "long", "steps": [{"type": "wait", "text": "=> ", "timeout_s": 5},
                                     {"type": "delay", "seconds": 30},
                                     {"type": "send", "text": "never"}]}
    seq = model.parse_sequence(raw)
    acts = model.compile_sequence(seq, {})
    dev, s = session_on(lambda inbox: UBoot(inbox), seq)
    dev.boot()
    run = engine.SequenceRun(s, acts)
    task = asyncio.ensure_future(run.run())
    await until(lambda: run.result.steps[0].state in ("running", "ok"))
    dev.out(b"=> ")
    await until(lambda: run.result.steps[1].state == "running")
    t0 = time.monotonic()
    s.stop("stopped", "stopped by a test")
    res = await asyncio.wait_for(task, 5)
    assert time.monotonic() - t0 < 1, "a stop ends a delay at once"
    assert res.state == "stopped" and res.step == 1 and res.reason == "stopped", res.to_dict()
    assert res.steps[2].state == "skipped" and b"never" not in dev.received
    # the device goes away (the mapping stops): the run fails with mapping_stopped
    dev, s = session_on(lambda inbox: UBoot(inbox), seq)
    run = engine.SequenceRun(s, acts)
    task = asyncio.ensure_future(run.run())
    await asyncio.sleep(0.1)
    s.inbox.close("the mapping stopped or restarted")
    res = await asyncio.wait_for(task, 5)
    assert res.state == "failed" and res.reason == "mapping_stopped", res.to_dict()
    print("engine: a stop ends a delay at once (the rest skipped); a mapping that stops ends "
          "the run (mapping_stopped)  OK")


async def _session_api():
    """The primitives a program uses (jobs.Jobs.start_custom): wait with groups, output."""
    inbox = engine.Inbox()
    dev = UBoot(inbox)
    dev.prompt = True
    s = engine.Session(dev, inbox)
    s.start()
    await s.send_line("version")
    found = await s.wait(re.compile(r"U-Boot (\d{4})\.(\d{2})"), 2)
    assert found.groups == ("2024", "01"), found
    await s.wait("=> ", 2)
    assert "U-Boot 2024.01" in s.output("send")
    await s.send_line("setenv x 1", echo=True)
    await s.wait("=> ", 2)
    await s.send_line("secret-password", secret=True)
    assert "secret-password" not in "".join(e[2] for e in s.transcript.entries
                                            if e[1] == "sent")
    await s.send_break()
    assert dev.breaks == 1
    await s.close()
    print("session primitives: wait with regex groups, output since the send, a secret kept "
          "out of the transcript, BREAK  OK")


def test_engine():
    for case in (_uboot, _errors_and_verify, _echo_check, _pacing, _stop_and_closed,
                 _session_api):
        asyncio.run(asyncio.wait_for(case(), 60))


# ------------------------------------------------------------------ the writer hold
def raw_mapping(**network):
    return MappingConfig.from_dict({"name": "hold", "serial": {"port": "/dev/ttyHOLD"},
                                    "network": {"bind_ip": "127.0.0.1", "port": 0,
                                                **network}})


async def _hold_on_runner():
    device = await FakeDevice().start()
    logs: list[str] = []
    try:
        async with running(raw_mapping(), device, logs) as runner:
            port = runner._server.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            await until(lambda: runner.status.client_count == 1)
            assert runner.other_writers()[0]["kind"] == "client"
            async with attach(runner, "sequence “t” (job 1, test)", job="1") as att:
                s = engine.Session(att.link, att.inbox)
                s.start()
                w.write(b"from-client")
                await w.drain()
                await asyncio.sleep(0.2)
                await s.send_line("from-job", b"\n")
                device.say(b"device says hi\n")
                got = b"".join(await read_for(r, 0.5))
                assert b"device says hi" in got, got            # the client still receives
                await s.wait("device says hi", 2)               # and so does the job
                assert not await runner.send_break("client x"), "a BREAK is refused"
                try:
                    async with attach(runner, "another"):
                        raise AssertionError("a second hold")
                except Busy as e:
                    assert "sequence “t”" in str(e)
                report = att.hold.report()
                await s.close()
            await until(lambda: b"from-job" in device.heard)
            assert b"from-client" not in device.heard, device.heard
            src = report["sources"]
            assert report["bytes"] == len(b"from-client"), report
            client = next(x for x in src if x["source"].startswith("client 127.0.0.1"))
            assert client["bytes"] == 11 and next(
                x for x in src if x["source"] == "client x")["breaks"] == 1, src
            assert runner.writer_hold is None and runner.status.bytes_dropped == 11
            # released: the client writes again
            w.write(b"after")
            await w.drain()
            await until(lambda: b"after" in device.heard)
            w.close()
            assert any("holds the serial port" in ln for ln in logs), logs
    finally:
        await device.close()
    print("hold: a TCP client's bytes discarded and counted while a job writes alone, its "
          "reading goes on; a BREAK refused; a second hold refused; released after  OK")


async def _hold_rfc2217_and_mqtt():
    events: list = []
    runner, ser = runner_with_port("rfc2217", events)
    h = hold.WriterHold("sequence “x” (job 2, test)", "2")
    assert runner.hold_writers(h) is None
    conn = await pump(runner, b"data" + sb(1, 0, 0, 0x4B, 0) + sb(5, 5))  # 19200 baud, BREAK on
    assert ser.baudrate == 9600 and not any(e[0] == "baudrate" for e in events), events
    assert not any(e[0] == "write" for e in events), "the client's data was discarded"
    replies = b""
    while not conn._out.empty():
        replies += conn._out.get_nowait() or b""
    # SET-BAUDRATE answered with the baud rate as it is (9600 = 0x2580)
    assert bytes([255, 250, 44, 101, 0, 0, 0x25, 0x80, 255, 240]) in replies, replies
    rep = h.report()["sources"][0]
    assert rep["settings"] == 2 and rep["bytes"] == 4, rep
    runner.release_writers(h)
    await pump(runner, sb(1, 0, 0, 0x4B, 0))
    assert ser.baudrate == 19200, "after the hold the change applies"
    # an MQTT write during a hold: refused with an error result, counted
    m = MappingConfig.from_dict({"name": "mq", "serial": {"port": "/dev/ttyQ"},
                                 "network": {"bind_ip": "127.0.0.1", "port": 4002},
                                 "mqtt": {"enabled": True, "host": "broker", "tx_enabled": True,
                                          "base_topic": "lab/one"}})
    runner = bridge.MappingRunner(m)
    published = []
    runner._mqtt = mock.Mock(publish_raw=lambda t, p: published.append((t, p)))
    runner._tx_topic = "lab/one/tx"
    h = hold.WriterHold("sequence “y” (job 3, test)", "3")
    runner.hold_writers(h)
    runner._on_mqtt_tx("lab/one/tx", b"reset\n")
    assert published == [("lab/one/tx/result",
                          b"error: sequence \xe2\x80\x9cy\xe2\x80\x9d (job 3, test) holds the "
                          b"serial port")], published
    assert not runner._tx_queue and h.report()["sources"][0]["messages"] == 1
    print("hold: an RFC 2217 SET-BAUDRATE / BREAK answered with the setting as it is and not "
          "applied (counted), applied after; an MQTT write refused with an error result  OK")


async def _hold_close_string_and_restore():
    """The mapping's own close string (the last client left mid-job) does not cross the
    job's data: it goes once the hold ends (unless a client came back meanwhile). What a
    client's leaving puts back on the line (RFC 2217 settings) waits for the hold to end
    and for the job's last bytes to leave the port. A port pool hands no client to a held
    mapping; a stopped runner can't be held."""
    m = MappingConfig.from_dict({"name": "hold", "serial": {"port": "/dev/ttyHOLD"},
                                 "options": {"closestr": "CLOSESTR\r\n"},
                                 "network": {"bind_ip": "127.0.0.1", "port": 0}})
    device = await FakeDevice().start()
    logs: list[str] = []
    try:
        async with running(m, device, logs) as runner:
            port = runner._server.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            await until(lambda: runner.status.client_count == 1)
            async with attach(runner, "transfer “fw.bin” (job 1, test)", job="1") as att:
                assert not runner.free_for("127.0.0.1"), "a pool passes a held mapping by"
                s = engine.Session(att.link, att.inbox)
                s.start()
                await s.write(b"<block 1>")
                w.close()                              # the TCP client leaves mid-job
                await until(lambda: runner.status.client_count == 0)
                await asyncio.sleep(0.3)
                await s.write(b"<block 2>")
                await asyncio.sleep(0.3)
                heard = bytes(device.heard)
                report = att.hold.report()
                await s.close()
            assert heard == b"<block 1><block 2>", heard
            assert not report["sources"], report       # deferred, not discarded
            await until(lambda: b"CLOSESTR" in device.heard)
            assert bytes(device.heard) == b"<block 1><block 2>CLOSESTR\r\n", device.heard
            assert runner.free_for("127.0.0.1")
            # a client that came back before the job ended: no close string then
            device.heard.clear()
            r, w = await asyncio.open_connection("127.0.0.1", port)
            await until(lambda: runner.status.client_count == 1)
            async with attach(runner, "sequence “s” (job 2, test)", job="2") as att:
                w.close()
                await until(lambda: runner.status.client_count == 0)
                r, w = await asyncio.open_connection("127.0.0.1", port)
                await until(lambda: runner.status.client_count == 1)
                await att.link.write(b"<job 2>")
            await asyncio.sleep(0.3)
            assert bytes(device.heard) == b"<job 2>", device.heard
            w.close()
            await until(lambda: b"CLOSESTR" in device.heard)
    finally:
        await device.close()
    # RFC 2217: a client changed the baud rate and left while a job held the port
    events: list = []
    runner, ser = runner_with_port("rfc2217", events)
    runner.mapping.options.rfc2217_restore_on_disconnect = True
    await pump(runner, sb(1, 0, 0, 0x4B, 0))          # 19200 baud, before the job
    assert ser.baudrate == 19200
    h = hold.WriterHold("sequence “x” (job 4, test)", "4")
    runner.hold_writers(h)
    runner.unless_held(runner._restore_port_settings)  # (what the client's leaving does)
    assert ser.baudrate == 19200, "not in the middle of the job"
    assert await runner.serial_write(b"bootm\r", "job", hold=h)
    transport = runner._link.writer.transport
    transport.pending = 6                              # the job's last bytes still go out
    runner.release_writers(h)
    await asyncio.sleep(0.1)
    assert ser.baudrate == 19200, "not under the job's last bytes"
    transport.pending = 0
    await until(lambda: ser.baudrate == 9600)          # put back once they left the port
    names = [(e[0], e[1]) for e in events if e[0] in ("write", "baudrate")]
    assert names[-2:] == [("write", b"bootm\r"), ("baudrate", 9600)], names
    # the open string of a port reopened mid-job: sent after the job, in its turn
    runner.mapping.options.openstr = "OPEN\r"
    h = hold.WriterHold("sequence “y” (job 5, test)", "5")
    runner.hold_writers(h)
    reader = asyncio.StreamReader()
    reader.feed_eof()                                  # (the port goes away at once)
    try:
        await runner._serial_session(reader, runner._link.writer)
    except ConnectionError:
        pass
    assert await runner.serial_write(b"<last>", "job", hold=h)
    assert not any(e[:2] == ("write", b"OPEN\r") for e in events), "not during the job"
    runner.release_writers(h)
    await until(lambda: any(e[:2] == ("write", b"OPEN\r") for e in events))
    names = [(e[0], e[1]) for e in events if e[0] == "write"]
    assert names[-2:] == [("write", b"<last>"), ("write", b"OPEN\r")], names
    assert not h.report()["sources"], h.report()
    # the next job taken while the last one's bytes still go out: it waits for them and
    # for the line to be put back (it never runs at a leaving client's settings)
    runner.status.state = "running"
    await pump(runner, sb(1, 0, 0, 0x4B, 0))          # a client's 19200 again
    assert ser.baudrate == 19200
    h = hold.WriterHold("sequence “a” (job 6, test)", "6")
    runner.hold_writers(h)
    runner.unless_held(runner._restore_port_settings)
    assert await runner.serial_write(b"<A's last>", "job", hold=h)
    transport.pending = 10
    runner.release_writers(h)
    seen: list = []

    async def job_b():
        async with attach(runner, "sequence “b” (job 7, test)", job="7") as att:
            seen.append(ser.baudrate)
            await att.link.write(b"<B>")

    b = asyncio.ensure_future(job_b())
    await asyncio.sleep(0.2)
    assert not seen, "job B took the port under job A's last bytes"
    transport.pending = 0
    await asyncio.wait_for(b, 5)
    assert seen == [9600], seen
    names = [(e[0], e[1]) for e in events if e[0] in ("write", "baudrate")]
    assert names[-3:] == [("write", b"<A's last>"), ("baudrate", 9600), ("write", b"<B>")], \
        names
    # a stopped runner: no hold (nothing would feed the job, nothing end it)
    stopped = bridge.MappingRunner(raw_mapping())
    try:
        async with attach(stopped, "x"):
            raise AssertionError("held a stopped runner")
    except Gone:
        pass
    print("hold: the close string sent after the job (not when a client came back), RFC "
          "2217 settings put back after the job's last bytes left the port, then a reopened "
          "port's open string; the next job waits for both; a pool skips a held mapping, a "
          "stopped runner can't be held  OK")


async def _bulk_memory():
    """A finished bulk job keeps nothing of the device in memory: no session (inbox), no
    run, no runner; the bulk keeps its summary."""
    m = MappingConfig.from_dict({"name": "b1", "serial": {"port": "/dev/ttyB1"},
                                 "network": {"bind_ip": "127.0.0.1", "port": 0}})
    device = await FakeDevice().start()
    tmp = tempfile.mkdtemp(prefix="s2n-bulk-")
    try:
        async with running(m, device, []) as runner:
            state = types.SimpleNamespace(
                data_dir=tmp,
                config=types.SimpleNamespace(get_mapping=lambda mid: m if mid == m.id else None),
                supervisor=types.SimpleNamespace(get_runner=lambda mid: runner),
                audit=lambda *a, **k: None, log=lambda *a, **k: None)
            js = jobs.Jobs(state)
            seq = model.parse_sequence({"name": "s", "steps": [
                {"type": "send", "text": "go"}, {"type": "wait", "text": "END",
                                                 "timeout_s": 10}]})
            bulk = await js.start_bulk(seq, [(m.id, {})],
                                       jobs.Who("a", "admin", "a", "127.0.0.1"))
            job = bulk.jobs[0]
            # (its send first: a wait looks from there, and "running" comes before the job's
            # marker on disk, which took the icacls of a new folder on a busy Windows runner
            # long enough for all the output to come before the send)
            await until(lambda: b"go" in device.heard)
            for _ in range(20):
                device.say(b"x" * 8192)
                await asyncio.sleep(0.01)
            device.say(b"END\n")
            await until(lambda: not job.running and job.persisted)
            assert job.session is None and job.run is None, "the device's output is let go"
            assert isinstance(bulk.jobs[0], dict) and bulk.jobs[0]["state"] == "done", bulk.jobs
            assert bulk.status()["state"] == "done" and job.id not in js._jobs
            st = await js.status_of(job.id)
            assert st["result"]["steps"][1]["state"] == "ok", st
    finally:
        await device.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("a finished bulk job: no session, inbox, run or runner kept; the bulk holds its "
          "summary, the steps are on disk  OK")


class _Line:
    """A traffic history line that keeps what it is told (history.manager.Line's calls)."""

    def __init__(self) -> None:
        self.store = object()   # (a store is open: sessions get ids)
        self.records: list = []
        self._sid = 0

    def open_session(self, kind, peer="", user="", role="", **attrs):
        self._sid += 1
        self.records.append(("open", self._sid, kind, str(user), peer, role, attrs))
        return self._sid

    def close_session(self, sid, reason="", **counters):
        self.records.append(("close", sid, reason, counters))

    def to_device(self, sid, data, **meta):
        self.records.append(("to", sid, bytes(data)))

    def event(self, what, user="", sid=0, **details):
        self.records.append(("event", what, sid, str(user), details))

    def __getattr__(self, name):   # from_device, pair, lost, set_settings, ...
        return lambda *a, **k: None


async def _hold_in_history():
    """A job in the line's traffic history (3.6.0): a session of kind job in its starter's
    name, its bytes, its DTR / RTS changes and BREAK in that session; the hold's start and
    end (the end with what the others lost); a client's refused writes and BREAK noted
    once each in the client's own session, never as session 0."""
    device = await FakeDevice().start()
    logs: list[str] = []
    line = _Line()
    who = jobs.Who("alice", "operator", "alice", "10.0.0.9")
    try:
        async with running(raw_mapping(), device, logs) as runner:
            runner.history = line   # (before the client: its session is in this line)
            port = runner._server.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            await until(lambda: runner.status.client_count == 1)
            client = next(rec[1] for rec in line.records if rec[0] == "open")
            async with attach(runner, "sequence “t” (job 7, alice)", job="7", who=who,
                              meta={"job_kind": "sequence"}) as att:
                job = att.session.sid
                assert job != client and att.session.user == "alice"
                for chunk in (b"one", b"two"):   # (noted once: the totals at the end)
                    w.write(chunk)
                    await w.drain()
                    await until(lambda c=chunk: runner.writer_hold.discarded and
                                sum(runner.writer_hold.discarded.values()) >= 3 * (
                                    1 + (c == b"two")))
                assert not await runner.send_break("client x", 0, "")
                await att.link.write(b"from-job\n")
                assert att.link.set_lines(dtr=False) and att.link.set_lines(dtr=True)
                await att.link.send_break()   # (raises when none was sent)
            await until(lambda: any(rec[:3] == ("close", job, "job ended")
                                    for rec in line.records))
            # the public hold API writes in the name of the session it is given
            async with hold.held(runner, "replay (job 8, bob)", job="8") as h:
                other = LineSession(line, "job", "10.0.0.8", "bob", "operator", job="8")
                assert await hold.write(runner, h, b"held-write\n", sid=other.sid)
                assert await hold.send_break(runner, h, sid=other.sid, user="bob")
            w.close()
    finally:
        await device.close()
    recs = line.records
    opened = next(rec for rec in recs if rec[:2] == ("open", job))
    assert opened[2:6] == ("job", "alice", "10.0.0.9", "operator") and \
        opened[6]["job"] == "7" and opened[6]["job_kind"] == "sequence", opened
    assert ("to", job, b"from-job\n") in recs and not any(
        rec[0] == "to" and rec[1] == 0 for rec in recs), recs
    mine = [(rec[1], rec[4]) for rec in recs if rec[0] == "event" and rec[2] == job]
    whats = [m[0] for m in mine]
    assert whats[0] == "hold-start" and whats[-1] == "hold-end", whats
    assert [m[1] for m in mine if m[0] == "serial-setting"] == [
        {"setting": "dtr", "value": False, "was": True},
        {"setting": "dtr", "value": True, "was": False}], mine
    assert "break" in whats, whats
    end = mine[-1][1]
    assert end["discarded"] == 6 and end["job"] == "7" and any(
        x["source"].startswith("client 127.0.0.1") and x["bytes"] == 6
        for x in end["sources"]) and any(x["source"] == "client x" and x["breaks"] == 1
                                          for x in end["sources"]), end
    refused = [rec for rec in recs if rec[0] == "event" and rec[1] == "write-refused"]
    data = [rec for rec in refused if rec[2] == client]
    assert len(data) == 1 and data[0][4]["why"] == "held" and data[0][4]["job"] == "7" and \
        data[0][4]["bytes"] == 3, refused
    assert any(rec[4].get("refused") == "break" and rec[4]["source"] == "client x"
               for rec in refused), refused
    assert ("to", other.sid, b"held-write\n") in recs and any(
        rec[:4] == ("event", "break", other.sid, "bob") for rec in recs), recs
    print("hold in the traffic history: the job's session in its starter's name (its bytes, "
          "DTR changes, BREAK), hold-start / hold-end with what the others lost, a client's "
          "refused writes noted once in its own session  OK")


def test_hold():
    asyncio.run(asyncio.wait_for(_hold_on_runner(), 60))
    asyncio.run(asyncio.wait_for(_hold_in_history(), 60))
    asyncio.run(asyncio.wait_for(_hold_rfc2217_and_mqtt(), 60))
    asyncio.run(asyncio.wait_for(_hold_close_string_and_restore(), 60))
    asyncio.run(asyncio.wait_for(_bulk_memory(), 60))


def test_may_still_write():
    """A long job (a repeat) ends when whoever started it may no longer write."""
    users = [types.SimpleNamespace(username="op", role="operator")]
    tok = types.SimpleNamespace(name="robot", role="operator", expired=lambda: False)
    cfg = types.SimpleNamespace(
        get_user=lambda n: next((u for u in users if u.username == n), None),
        api_tokens=[tok], api_token_hash="", api_token_role="admin",
        admin_ui=types.SimpleNamespace(require_login=True, anonymous_role="operator"))
    js = jobs.Jobs(types.SimpleNamespace(config=cfg))
    op = jobs.Who("op", "operator", "op", "1.2.3.4", account="op")
    robot = jobs.Who("api-token:robot", "operator", "api-token:robot", "1.2.3.4", True)
    anon = jobs.Who("(no login) 1.2.3.4", "operator", "(no login)", "1.2.3.4")
    assert js.may_still_write(op) and js.may_still_write(robot)
    assert not js.may_still_write(anon), "login is required again"
    users[0].role = "viewer"
    cfg.api_tokens = []
    assert not js.may_still_write(op) and not js.may_still_write(robot)
    # a personal access token: it must still be there, unexpired, switched on, its account
    # able to act and an operator
    from ser2netweb.config import AppConfig, PersonalToken
    real = AppConfig.from_dict({"users": [{"username": "op", "password_hash": "x" * 20,
                                           "role": "operator", "pwd_version": 1}]})
    mine = PersonalToken(id="0123456789abcdef", name="mine", sha256="0" * 64,
                         role="operator", user="op", source="local")
    real.personal_tokens = [mine]
    js = jobs.Jobs(types.SimpleNamespace(config=real))
    who = jobs.Who("op", "operator", mine.audit_label, "1.2.3.4", True, account="op",
                   token=mine.id)
    assert js.may_still_write(who)
    real.personal_tokens_enabled = False
    assert not js.may_still_write(who), "personal tokens switched off"
    real.personal_tokens_enabled = True
    mine.expires = time.time() - 1
    assert not js.may_still_write(who), "the token expired"
    mine.expires = 0
    real.users[0].role = "viewer"
    assert not js.may_still_write(who), "its account is a viewer now"
    real.users[0].role = "operator"
    assert js.may_still_write(who)
    # its account rests (LDAP / SSO, not signed in for so many days): as a request of its
    from ser2netweb.signins import SignIns
    real.users[0].source = mine.source = "oidc"
    real.oidc.enabled = True
    mine.created, real.personal_token_idle_days = time.time() - 40 * 86400, 30
    js = jobs.Jobs(types.SimpleNamespace(config=real, signins=SignIns()))
    assert js.may_still_write(who), "just started, the sign-ins aren't read yet"
    js.state.signins.loaded = True
    assert not js.may_still_write(who), "its account has not signed in for 30 days"
    js.state.signins.note("op", "oidc")
    assert js.may_still_write(who)
    real.personal_tokens = []
    assert not js.may_still_write(who), "the token was deleted"
    print("a repeat's starter: an account turned viewer, a deleted token, open access off, "
          "a personal access token deleted, expired, resting or switched off end it  OK")


def test_frame_seconds():
    """A byte's time on the line, for the XMODEM sender's wait after a resent block: its
    whole frame (start, data, parity, stop bits) at the baud rate, from the open port, else
    from the mapping's settings."""
    from ser2netweb.sequences.port import frame_seconds
    conf = types.SimpleNamespace(baudrate=9600, bytesize=8, parity="N", stopbits=1)
    assert abs(frame_seconds(None, conf) - 10 / 9600) < 1e-12
    for parity, stop, bits in (("N", 1, 10), ("E", 1, 11), ("N", 2, 11), ("O", 2, 12)):
        ser = types.SimpleNamespace(baudrate=1200, bytesize=8, parity=parity, stopbits=stop)
        assert abs(frame_seconds(ser, conf) - bits / 1200) < 1e-12, (parity, stop)
    seven = types.SimpleNamespace(baudrate=0, bytesize=7, parity="E", stopbits=1)
    assert abs(frame_seconds(seven, conf) - 10 / 9600) < 1e-12   # (no baud on the port)
    assert frame_seconds(None, types.SimpleNamespace(baudrate=0)) == 0.0
    print("a byte's line time: start + data + parity + stop bits at the baud rate  OK")


def test_unsupported():
    for raw, code in (({"kind": "serialbridge", "serial": {"port": "/dev/a"},
                        "serial_b": {"port": "/dev/b"}}, "kind"),
                      ({"network": {"protocol": "modbus"}}, "modbus"),
                      ({"network": {"read_only": True}}, "read_only"),
                      ({}, "stopped")):
        m = MappingConfig.from_dict({"name": "u", "serial": {"port": "/dev/u"}, **raw})
        assert unsupported_code(m, None)[0] == code, (raw, unsupported_code(m, None))
    print("jobs refuse a serial-to-serial bridge, the Modbus gateway, a read-only or a "
          "stopped mapping  OK")


def test_retention_and_library():
    folder = tempfile.mkdtemp(prefix="s2n-jobs-")
    try:
        _job_store(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    assert (store.JOBS_KEEP, store.BYTES_KEEP, jobs.WAIT_MAX_S, engine.TRANSCRIPT_MAX) == \
        (500, 200 * 1024 * 1024, 60.0, 1024 * 1024)
    _library_checks()
    _store_failures()


def _store_failures():
    """Files that can't be written: a job interrupted before is still listed (its marker
    stays for the next start), nothing of a job half written is left, transcripts left by
    an older release are deleted; half a surrogate pair is written as "?"."""
    folder = tempfile.mkdtemp(prefix="s2n-jobs-")
    logs: list[str] = []
    try:
        jobs_dir = os.path.join(folder, "jobs")
        s = store.JobStore(jobs_dir)
        jid = "a" * 16
        status = {"id": jid, "kind": "repeat", "title": "poll", "mapping": "m",
                  "mapping_name": "M", "state": "running", "started": 1000.0}
        s.started(status)
        marker = f"running-{jid}.json"

        def full(self, name, data):
            raise OSError(28, "No space left on device")

        js = jobs.Jobs(types.SimpleNamespace(data_dir=folder, log=logs.append))
        with mock.patch.object(store.JobStore, "_write", full):
            asyncio.run(js.load())
        assert [x["state"] for x in js.listing()] == ["interrupted"], js.listing()
        assert any("No space left" in line for line in logs), logs
        got = asyncio.run(js.status_of(jid))
        assert got["result"]["reason"] == "interrupted" and \
            asyncio.run(js.transcript_text(jid)).startswith("# ser2netweb repeat “poll”")
        assert os.listdir(jobs_dir) == [marker], os.listdir(jobs_dir)
        with mock.patch.object(store.JobStore, "load", side_effect=RuntimeError("odd")):
            asyncio.run(js.load())
        assert "RuntimeError: odd" in logs[-1], logs
        again = store.JobStore(jobs_dir)
        again.load()
        assert [x["state"] for x in again.summaries()] == ["interrupted"]
        assert marker not in os.listdir(jobs_dir), "written once there is room"
        # the transcript fits, the status does not: neither stays, nor a half-written file
        kept = sorted(os.listdir(jobs_dir))
        real = os.replace

        def no_status(src, dst):
            if dst.endswith(".json"):
                raise OSError(28, "No space left on device")
            return real(src, dst)

        done = dict(status, id="b" * 16, state="done", ended=2000.0, result={"state": "done"})
        with mock.patch.object(store.os, "replace", no_status):
            assert not again.finished(done, [[1.0, "sent", "x"]])
        assert sorted(os.listdir(jobs_dir)) == kept, os.listdir(jobs_dir)
        # one left by an older release: deleted at the start (other names are not touched)
        orphan = f"{5000:013d}-{'c' * 16}.transcript.gz"
        for name in (orphan, "notes.transcript.gz"):
            with open(os.path.join(jobs_dir, name), "wb") as fh:
                fh.write(b"x" * 100)
        store.JobStore(jobs_dir).load()
        assert sorted(os.listdir(jobs_dir)) == sorted(kept + ["notes.transcript.gz"])
        odd = dict(done, title="cut \ud83d")
        assert again.finished(odd, [[1.0, "sent", "\ud83d"]])
        assert again.status(odd["id"])["title"] == "cut ?"
        assert again.transcript(odd["id"]) == [[1.0, "sent", "?"]]
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("jobs on a full disk: an interrupted one listed, its marker kept for the next "
          "start; nothing half written stays; old transcripts without a status deleted  OK")


def _job_store(folder):
    """Finished jobs on disk: kept by count and by size (the oldest go first), read back
    (status with steps, transcript), listed again by a new store; a job left running
    becomes interrupted."""
    s = store.JobStore(folder)

    def status(i, **extra):
        return {"id": f"{i:016x}", "kind": "sequence", "title": f"j{i}", "mapping": "m",
                "mapping_name": "M", "state": "done", "started": 1000.0 + i,
                "ended": 1000.5 + i, "result": {"state": "done", "steps": [{"index": 0}]},
                **extra}

    with mock.patch.object(store, "JOBS_KEEP", 5):
        for i in range(8):
            assert s.finished(status(i), [[1000.0 + i, "sent", f"line {i}"]])
        assert [x["title"] for x in s.summaries()] == [f"j{i}" for i in range(7, 2, -1)]
        assert len([n for n in os.listdir(folder) if n.endswith(".json")]) == 5
    assert s.status(f"{7:016x}")["result"]["steps"] == [{"index": 0}]
    assert "steps" not in s.summaries()[0]["result"], "the list has no steps"
    assert s.transcript(f"{7:016x}") == [[1007.0, "sent", "line 7"]]
    assert s.status(f"{1:016x}") is None, "pruned"
    # by size: a big transcript pushes the oldest out
    noise = [[2000.0, "received", os.urandom(30000).hex()]]   # (hex of random: barely shrinks)
    with mock.patch.object(store, "BYTES_KEEP", 1000):
        s.finished(status(20), noise)
        kept = [x["title"] for x in s.summaries()]
        assert kept == ["j20"], kept   # (the newest stays, alone over the size)
    # a new store (a restart) lists them again; a marker left running is interrupted
    s.started(status(30, state="running", step=2))
    again = store.JobStore(folder)
    loaded = again.load()
    assert any(x["title"] == "j20" for x in loaded)
    gone = next(x for x in again.summaries() if x["id"] == f"{30:016x}")
    assert gone["state"] == "interrupted" and gone["result"]["reason"] == "interrupted", gone
    assert not any(n.startswith("running-") for n in os.listdir(folder))
    assert again.notes and "interrupted" in again.notes[0]
    print("jobs on disk: kept by count and size (oldest first), status and transcript read "
          "back, listed after a restart, a job left running becomes interrupted  OK")


def _library_checks():
    # the library: its shape fixed on load, with notes; pruned with accounts and mappings
    notes: list[str] = []
    lib = library.normalize({"shared": [{"id": "x", "name": "a", "text": "a"}, 5],
                             "mappings": {"m1": [{"id": "0123456789abcdef", "name": "b",
                                                  "kind": "sequence", "steps": []}],
                                          "m2": "no"},
                             "users": []}, notes)
    assert len(notes) == 4 and len(lib["shared"][0]["id"]) == 16, notes
    assert library.view(lib["mappings"]["m1"][0], "mapping", "m1")["problem"]
    assert library.find(lib, "0123456789abcdef")[:2] == ("mapping", "m1")
    # why an item can't be used: in the language of whoever asks, whoever asked first
    stored = lib["mappings"]["m1"][0]
    whys = []
    for lang in ("tr", "en", "tr"):
        token = i18n.set_language(lang)
        try:
            whys.append(library.problem(stored))
        finally:
            i18n.reset(token)
    assert whys[1] == "steps: a sequence needs at least one step" and \
        whys[0] == whys[2] != whys[1], whys
    # (a hand edit with half a surrogate pair: listed with why, its size known)
    cut = {"id": "6" * 16, "name": "x\ud83d", "text": "a"}
    assert library.problem(cut).startswith("name: ") and library.size_of(cut) > 0
    assert library.normalize("bad", notes) == library.empty()
    lib["users"] = {"gone": [{"id": "1" * 16, "name": "c", "text": "c"}],
                    "kept": [{"id": "2" * 16, "name": "d", "text": "d"}]}
    assert library.prune(lib, {"m9"}, {"kept"}) and list(lib["users"]) == ["kept"] \
        and lib["mappings"] == {}
    may = library.may_edit
    assert may("shared", 3, "a") and not may("shared", 2, "a")
    assert may("mapping", 2, "") and not may("mapping", 1, "a")
    assert may("personal", 2, "a", "a") and not may("personal", 2, "a", "b") \
        and not may("personal", 3, "") and not may("personal", 1, "a")
    raw = library.to_raw(lib)
    raw["users"]["kept"][0]["name"] = "changed"
    assert lib["users"]["kept"][0]["name"] == "d", "to_raw gives a copy"
    # a copied mapping gets its own copies of the mapping's list (new ids)
    lib["mappings"] = {"src": [{"id": "3" * 16, "name": "e", "text": "e"}]}
    assert library.copy_list(lib, "src", "dst") == 1
    assert lib["mappings"]["dst"][0]["name"] == "e" and lib["mappings"]["dst"][0]["id"] != "3" * 16
    assert library.copy_list(lib, "none", "x") == 0 and "x" not in lib["mappings"]
    # the size cap: a change that makes the library larger past it is refused, one that
    # makes it smaller never (a library over the cap can be cleaned up); a Copy whose list
    # would take the library past it is refused (the dashboard copies the mapping alone)
    saved = library.LIBRARY_MAX_BYTES
    try:
        big = {"id": "4" * 16, "name": "big", "text": "x" * 1500}
        lib = {"shared": [], "mappings": {"src": [big]}, "users": {}}
        library.LIBRARY_MAX_BYTES = 2000
        assert library.copy_problem(lib, "src"), "a Copy past the cap"
        assert not library.copy_problem(lib, "none"), "nothing to copy"
        library.LIBRARY_MAX_BYTES = 4000
        assert not library.copy_problem(lib, "src")
        library.LIBRARY_MAX_BYTES = 1000            # (over the cap already: a hand edit)
        small = {"id": big["id"], "name": "big", "text": "x"}
        assert not library.size_problem(lib, small, replacing=big["id"]), "shrinking is fine"
        bigger = {"id": big["id"], "name": "big", "text": "x" * 1600}
        assert library.size_problem(lib, bigger, replacing=big["id"]), "growing is not"
        assert library.size_problem(lib, {"id": "5" * 16, "name": "n", "text": "n"})
        lib["mappings"]["src"] = [small]            # (as library_put stores it, then checks)
        assert not library.size_problem(lib, small, replacing=big["id"], counted=True,
                                        replaced_size=library.size_of(big))
    finally:
        library.LIBRARY_MAX_BYTES = saved
    print("the library's shape fixed on load, pruned, who may edit what, a mapping's list "
          "copied with it; its size cap refuses growth and a Copy past it, never a "
          "shrinking edit  OK")


if __name__ == "__main__":
    test_model()
    test_engine()
    test_hold()
    test_unsupported()
    test_frame_seconds()
    test_retention_and_library()
    test_may_still_write()
    print("\nPASS: the console's sequences")
