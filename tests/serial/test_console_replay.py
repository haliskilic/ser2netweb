"""The device's last output a web console opens with (options.console_replay_kb; no serial
device: a stand-in port).

  - ReplayBuffer: at most its size, the newest bytes; cut at the front it starts at a line
    (or a whole UTF-8 character); 0 keeps nothing; the times of its first and last byte;
    one byte at a time stays bounded;
  - console_ws: with &replay=1 (protocol 2) a notice {"replay", "since", "until"}, the bytes
    in one message, then live data — joined exactly while the device talks: nothing missing,
    nothing twice; without it, with 0 KB, or with nothing kept, as before; a viewer gets the
    device's output only, never what was sent to it; a browser that takes nothing of it is
    closed as any other;
  - the option: 16 by default, an older release's file and form keep working, a value out of
    range takes the nearest one with a note.

Run: python3 tests/serial/test_console_replay.py
"""
import asyncio
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import free_port
from tests._slowport import SlowPort, running
from tests.serial.test_console_feed import Harness

from ser2netweb.config import MappingConfig
from ser2netweb.engine import replaybuf
from ser2netweb.engine.replaybuf import ReplayBuffer
from ser2netweb.web.routes import console
from ser2netweb.web.routes.forms import _build_mapping_dict, _preserve_unmanaged_fields


def test_buffer():
    b = ReplayBuffer(100)
    assert b.snapshot() is None
    with mock.patch.object(replaybuf.time, "time", side_effect=[10.0, 20.0, 30.0]):
        b.feed(b"first line\n")
        b.feed(b"second\n")
        b.feed(b"login: ")
    r = b.snapshot()
    assert r.data == b"first line\nsecond\nlogin: " and (r.since, r.until) == (10.0, 30.0), r
    with mock.patch.object(replaybuf.time, "time", return_value=40.0):
        b.feed(b"x" * 78 + b"\nlast")   # 108 bytes: the first line loses its beginning
    r = b.snapshot()
    assert r.data == b"second\nlogin: " + b"x" * 78 + b"\nlast", r.data
    assert (r.since, r.until) == (20.0, 40.0), r
    b.feed(b"y" * 1000)                 # one read larger than the buffer
    assert b.snapshot().data == b"y" * 100
    b.feed("ğ".encode() * 50 + b"z")   # no line in it: from a whole character on
    assert b.snapshot().data == "ğ".encode() * 49 + b"z", b.snapshot().data
    b.feed(b"q" * 99 + b"\n")           # the only line break is its end: kept
    assert b.snapshot().data == b"q" * 99 + b"\n"
    for size in (1024, 4096, 16384):   # one line redrawn by CRs, then a prompt: most of it stays
        cr = ReplayBuffer(size)
        cr.feed(b"progress 10%\r" * 3000 + b"\n$ ")
        assert len(cr.snapshot().data) >= size * 3 // 4 - 1, (size, len(cr.snapshot().data))
    b.clear()
    assert b.snapshot() is None
    off = ReplayBuffer(0)
    off.feed(b"abc")
    assert off.snapshot() is None
    slow, now = ReplayBuffer(16 * 1024), [0.0]
    with mock.patch.object(replaybuf.time, "time", side_effect=lambda: now[0]):
        for i in range(60000):
            now[0] += 2.0
            slow.feed(b"%d" % (i % 10))
    assert len(slow._buf) == 16 * 1024 + replaybuf.LEAD and len(slow._marks) <= replaybuf.MARKS_MAX + 8, \
        len(slow._marks)
    r = slow.snapshot()
    assert r.until == 120000.0 and 0 <= (120000 - 2 * 16384) - r.since <= 2 * 66, r.since
    print("replay buffer: bounded, starts at a line or a whole character, its times  OK")


def test_sequences():
    """Where a cut buffer begins and ends: never inside an escape sequence."""
    def kept(size, *chunks):
        b = ReplayBuffer(size)
        for c in chunks:
            b.feed(c)
        return b.snapshot()
    # a progress line with CRs only, the one line end far behind: the output isn't lost
    r = kept(16384, b"progress 10%\r" * 3000, b"\n$ ")
    assert r.data.startswith(b"progress 10%\r") and len(r.data) > 16000 and r.data.endswith(b"\n$ "), r.data[:30]
    # a full-screen program: from an escape sequence on, wherever the limit falls in it
    for shift in range(20):
        r = kept(16384, b"\x1b[12;34H\x1b[31mAB" * 2000 + b"." * shift)
        assert r.data[:1] == b"\x1b" and len(r.data) > 16300, (shift, r.data[:20])
    # neither CR nor ESC near: not inside the sequence the limit cut
    for shift in range(9):
        r = kept(9000, b"x" * 500 + b"\x1b[1;31mA" + b"B" * (8990 + shift))
        assert r.data.replace(b"\x1b[1;31m", b"").strip(b"AB") == b"" and len(r.data) >= 8990, (shift, r.data[:20])
    r = kept(9000, b"x" * 500 + b"\x1b]0;a title\x07" + b"B" * 8995)
    assert r.data == b"B" * 8995, r.data[:20]
    # an end inside a sequence: its beginning goes with the live data
    for tail in (b"\x1b", b"\x1b[", b"\x1b[1;3", b"\x1b]0;tit", b"\x1b(", b"\x1bP1$r"):
        r = kept(1000, b"ok " + tail)
        assert (r.data, r.rest) == (b"ok ", tail), (tail, r)
    for tail in (b"\x1b[1;31m", b"\x1b[1mred", b"\x1bM", b"\x1b]0;t\x07", b"\x1b(B", b"\x1b]0;t\x1b\\"):
        r = kept(1000, b"ok " + tail)
        assert (r.data, r.rest) == (b"ok " + tail, b""), (tail, r)
    print("replay buffer: begins and ends outside of escape sequences  OK")


def _mapping(**options):
    return MappingConfig.from_dict({
        "id": "m1", "name": "M1", "serial": {"port": "/dev/fake"}, "options": options,
        "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                    "port": free_port()}})


async def _until(check, seconds=10):
    end = asyncio.get_running_loop().time() + seconds
    while not check():
        assert asyncio.get_running_loop().time() < end, "waited in vain"
        await asyncio.sleep(0.01)


def _open(h, role="admin", replay="1", v="2", **kw):
    h.cfg.users[0].role = role
    s = h.socket(**kw)
    s.query_params = {k: x for k, x in (("v", v), ("replay", replay)) if x}
    return s, asyncio.create_task(h.console(s))


def test_join_under_load():
    async def run():
        port, h, logs = SlowPort(), Harness(), []
        async with running(_mapping(console_replay_kb=4), port, logs) as runner:
            h.runners["m1"] = runner
            await _until(lambda: port.opens)
            sent, stop = bytearray(), asyncio.Event()

            async def device():
                n = 0
                while not stop.is_set():
                    line = b"line %06d\r\n" % n
                    n += 1
                    sent.extend(line)
                    port.say(line)
                    await asyncio.sleep(0)
            talking = asyncio.create_task(device())
            await _until(lambda: len(sent) > 20000)
            for role in ("admin", "viewer", "operator") * 4:
                s, task = _open(h, role)
                await _until(lambda: len(s.frames) > 3)
                s.leave()
                await asyncio.wait_for(task, 5)
                note, data = s.frames[0], b"".join(f for f in s.frames[1:] if isinstance(f, bytes))
                assert note["replay"] == len(s.frames[1]) and 3000 < note["replay"] <= 4096, note
                assert 0 < note["since"] <= note["until"], note
                assert all(isinstance(f, bytes) for f in s.frames[1:]), "bytes were dropped"
                assert data.startswith(b"line "), data[:30]
                at = sent.find(data[:13])
                assert bytes(sent[at:at + len(data)]) == data, "missing or shown twice"
            stop.set()
            await talking
    asyncio.run(run())
    print("console: the earlier output and the live data join exactly under load  OK")


def test_who_gets_what():
    async def run():
        port, h = SlowPort(), Harness()
        async with running(_mapping(), port, []) as runner:
            h.runners["m1"] = runner
            await _until(lambda: port.opens)
            s, task = _open(h)
            await asyncio.sleep(0.05)
            assert s.frames == [], "nothing kept: no notice"
            port.say(b"login: ")
            await _until(lambda: s.frames)
            assert await runner.serial_write(b"secret-password\r", "a client")
            s.leave()
            await task
            for role in ("viewer", "admin"):
                s, task = _open(h, role)
                await _until(lambda: len(s.frames) == 2)
                assert s.frames[0]["replay"] == 7 and s.frames[1] == b"login: ", s.frames
                s.leave()
                await task
            port.say(b"\x1b[1;3")     # half a sequence: it ends in the live data
            await asyncio.sleep(0.05)
            s, task = _open(h)
            await _until(lambda: len(s.frames) == 3)
            port.say(b"1mred")
            await _until(lambda: len(s.frames) == 4)
            assert s.frames[0]["replay"] == 7 and s.frames[1:] == [b"login: ", b"\x1b[1;3", b"1mred"], s.frames
            s.leave()
            await task
            for kw in ({"replay": ""}, {"v": ""}):   # an old page, protocol 1
                s, task = _open(h, **kw)
                await asyncio.sleep(0.05)
                assert s.frames == [], (kw, s.frames)
                s.leave()
                await task
            # a browser that takes nothing of it: closed once its live data is dropped
            with mock.patch.object(console, "STALL_S", 0.2), \
                    mock.patch.object(console, "CLOSE_WAIT_S", 0.1), \
                    mock.patch.object(console, "FEED_MAX_BYTES", 1000):
                s, task = _open(h, stuck=True)
                end = time.monotonic() + 10
                while not task.done() and time.monotonic() < end:   # (Windows: 0.01 s may be none)
                    port.say(b"x" * 500)
                    await asyncio.sleep(0.02)
                await asyncio.wait_for(task, 5)
                assert s.closed[0] == console.CLOSE_SLOW, s.closed
        async with running(_mapping(console_replay_kb=0), port, []) as runner:
            h.runners["m1"] = runner
            await _until(lambda: port.opens == 2)
            port.say(b"boot\n")
            await _until(lambda: runner.status.bytes_in)
            s, task = _open(h)
            await asyncio.sleep(0.05)
            assert s.frames == [], "0 = off"
            s.leave()
            await task
    asyncio.run(run())
    print("console: asked for only by a new page, 0 = empty, never what was typed  OK")


def test_option():
    assert _mapping().options.console_replay_kb == 16
    assert _mapping().to_dict()["options"]["console_replay_kb"] == 16
    for value, used in ((-1, 0), (0, 0), (256, 256), (9999, 256)):
        m = _mapping(console_replay_kb=value)
        assert m.options.console_replay_kb == used, (value, m.options.console_replay_kb)
        assert bool([n for n in m.input_notes if n.warning]) == (value != used), m.input_notes
        m.validate()
    form = {"name": "n", "network_mode": "server", "network_protocol": "raw"}
    got = MappingConfig.from_dict(_build_mapping_dict(dict(form, opt_console_replay_kb="64"),
                                                      strict=False))
    assert got.options.console_replay_kb == 64
    stored = _mapping(console_replay_kb=0)
    edited = MappingConfig.from_dict(_build_mapping_dict(form, strict=False))
    _preserve_unmanaged_fields(edited, stored, form)
    assert edited.options.console_replay_kb == 0, "an older peer's edit switched it on"
    print("console_replay_kb: default, range, an older form keeps it  OK")


def main():
    test_buffer()
    test_sequences()
    test_join_under_load()
    test_who_gets_what()
    test_option()
    print("\nPASS: the console's earlier output")


if __name__ == "__main__":
    main()
