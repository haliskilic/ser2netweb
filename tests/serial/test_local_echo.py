"""serial.advanced.local_echo: an RS-485 adapter that returns what is sent (engine/echo.py).

  * EchoFilter takes exactly one copy of each write out, also split, together with the
    reply, or with a damaged byte in it, and lets everything else through in order; what only
    begins like the echo comes out after a short wait, and no echo is looked for after its
    time;
  * a raw mapping, its console, MQTT open string and the counters: "on" leaves the echo out
    (it is marked in the trace and the history), "auto" and "off" pass it on as before;
  * a serial-to-serial bridge: each side has its own setting;
  * the setting in the form, a save's check, a stored value that is none, the REST schema.

Run: python3 tests/serial/test_local_echo.py
"""
import asyncio
import os
import random
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.config import ConfigError, MappingConfig, local_echo
from ser2netweb.engine import echo as E
from ser2netweb.engine import modbus
from ser2netweb.engine.bridge import MappingRunner, _ClientConn

CHAR = 11 / 115200


def filtered():
    out, echoes = bytearray(), bytearray()
    return E.EchoFilter(out.extend, echoes.extend), out, echoes


async def test_filter():
    req = bytes.fromhex("010300000002c40b")
    reply = bytes.fromhex("010304000a000bda37")
    for cuts in ([req + reply], [req, reply], [req[:3], req[3:] + reply[:2], reply[2:]],
                 [bytes([b]) for b in req + reply], [b"\x00" + req + reply]):
        f, out, echoes = filtered()
        f.sent(req, CHAR)
        for part in cuts:
            f.feed(part)
        extra = b"\x00" if cuts[0][:1] == b"\x00" else b""
        assert bytes(out) == extra + reply and bytes(echoes) == req, (cuts, bytes(out))
        assert (f.taken, f.missed) == (len(req), 0)
    # the device answers with the same bytes (a Modbus FC6): the second copy is its own
    f, out, _ = filtered()
    f.sent(req, CHAR)
    f.feed(req + req)
    assert bytes(out) == req, bytes(out)
    # the search begins again inside what only looked like the echo
    f, out, _ = filtered()
    f.sent(b"aab", CHAR)
    f.feed(b"aaab!")
    assert bytes(out) == b"a!", bytes(out)
    # two writes, their echoes in one piece
    f, out, _ = filtered()
    f.sent(b"one", CHAR)
    f.sent(b"two", CHAR)
    f.feed(b"onetwo#")
    assert bytes(out) == b"#", bytes(out)
    print("one copy of each write is taken out, however it is split  OK")


async def test_filter_damaged_and_late():
    data = bytes(range(64))
    f, out, _ = filtered()
    f.sent(data, CHAR)
    f.feed(data[:30] + b"\xff" + data[31:] + b"reply")
    assert bytes(out) == b"\xffreply" and f.missed == 1, (bytes(out), f.missed)
    # a short one that is damaged is passed on whole
    f, out, _ = filtered()
    f.sent(b"hello", CHAR)
    f.feed(b"heLlo")
    assert bytes(out) == b"heLlo", bytes(out)
    # what begins like the echo is held back for a moment only
    f, out, _ = filtered()
    f.sent(b"PING\r", CHAR)
    f.feed(b"PI")
    assert not out
    end = asyncio.get_running_loop().time() + 5
    while not out and asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.01)
    assert bytes(out) == b"PI", bytes(out)
    # after its time no echo is looked for
    late, E.ECHO_LATE_S = E.ECHO_LATE_S, 0.05
    try:
        f, out, _ = filtered()
        f.sent(b"PING\r", CHAR)
        await asyncio.sleep(0.2)
        f.feed(b"PING\r")
        assert bytes(out) == b"PING\r" and f.missed == 1, (bytes(out), f.missed)
    finally:
        E.ECHO_LATE_S = late
    # bounded, and a port that closes gives back what was held
    f, out, _ = filtered()
    for _ in range(6):
        f.sent(bytes(100_000), CHAR)
    assert f._waiting <= E.ECHO_MAX and f.missed == 4, (f._waiting, f.missed)
    f, out, _ = filtered()
    f.sent(b"AB", CHAR)
    f.feed(b"A")
    f.reset()
    f.feed(b"AB")
    assert bytes(out) == b"AAB", bytes(out)
    print("damaged, late, missing and too many echoes: nothing of the device's is lost  OK")


async def test_damaged_anywhere():
    """One damaged byte at any place of a long echo, in reads of any size: that byte, and at
    most the three good ones before it, are passed on; the answer and the next echo are whole."""
    data, answer = bytes(range(100, 200)), b"<answer>"
    for size in (1, 2, 3, 4, 5, 7, 16, 19, 20, 64, 100, 250):
        for at in range(len(data)):
            f, out, echoes = filtered()
            f.sent(data, CHAR)
            f.sent(b"next one", CHAR)
            line = data[:at] + b"\x00" + data[at + 1:] + answer + b"next one" + answer
            for i in range(0, len(line), size):
                f.feed(line[i:i + size])
            # (damaged before it is recognised: passed on whole, as a short one is)
            most = 4 if at >= E.ECHO_SURE else len(data)
            passed = bytes(out[:-2 * len(answer)])
            assert out.endswith(answer * 2), (size, at, bytes(out))
            assert b"\x00" in passed and len(passed) <= most, (size, at, len(passed))
            assert len(out) + len(echoes) == len(line), (size, at)
    print("a damaged byte anywhere in an echo: at most four bytes pass on  OK")


async def test_filter_random():
    rng = random.Random(3130)
    for i in range(300):
        f, out, echoes = filtered()
        sent = [bytes(rng.choice(b"ab") for _ in range(rng.randint(1, 40)))
                for _ in range(rng.randint(1, 4))]
        line = b""
        for part in sent:       # (each echo whole, then an answer that is no echo)
            line += part + b"<ok>"
        for part in sent:
            f.sent(part, CHAR)
        while line:
            n = rng.randint(1, 30)
            f.feed(line[:n])
            line = line[n:]
        assert bytes(echoes) == b"".join(sent), (i, sent)
        assert bytes(out) == b"<ok>" * len(sent), (i, sent, bytes(out))
    print("300 random lines: every echo out, every answer through  OK")


def request(i, distinct):
    unit = 1 + i % distinct
    return (modbus.rtu_wrap(unit, bytes([3, 0, i % distinct, 0, 2])),
            modbus.rtu_wrap(unit, bytes([3, 4, 0, i % 250, 0, 7])))


async def test_after_a_lost_echo():
    """A damaged or lost echo costs itself only: the next ones are found, no answer is."""
    for lost in (True, False):
        for distinct in (1, 5, 100):
            for period in (0.02, 0.12):
                f, out, _ = filtered()
                for i in range(12):
                    req, reply = request(i, distinct)
                    out.clear()
                    f.sent(req, CHAR)
                    echo = req if i != 3 else b"" if lost else req[:3] + b"\xee" + req[4:]
                    f.feed(echo + reply[:2])
                    f.feed(reply[2:])
                    assert out.endswith(reply), (lost, distinct, period, i, out.hex())
                    assert i == 3 or bytes(out) == reply, (lost, distinct, period, i, out.hex())
                    await asyncio.sleep(period)
                assert f.missed <= 1, f.missed
    # a long write whose end was lost, then the next one's echo
    f, out, _ = filtered()
    f.sent(bytes(range(40)), CHAR)
    f.sent(b"second write", CHAR)
    f.feed(bytes(range(30)) + b"second write" + b"answer")
    assert bytes(out) == b"answer" and f.missed == 1, bytes(out)
    # what the device says while an echo is lost is no echo of a short later write
    f, out, _ = filtered()
    f.sent(b"status\r", CHAR)
    f.sent(b"ok", CHAR)
    f.feed(b"ok 12\r")
    assert bytes(out) == b"ok 12\r", bytes(out)
    # an answer equal to a lost echo is taken for it, once; the next exchange is right again
    f, out, _ = filtered()
    write = modbus.rtu_wrap(1, bytes.fromhex("0600010007"))
    f.sent(write, CHAR)
    f.feed(write)
    assert not out
    await asyncio.sleep(0.12)
    f.sent(write, CHAR)
    f.feed(write + write)
    assert bytes(out) == write, bytes(out)
    print("after a damaged or lost echo the next ones are found, answers stay whole  OK")


async def test_never_the_devices():
    """Random echoes lost or damaged, answers of short frames alike: every byte of an answer
    that does not repeat its request comes through."""
    rng = random.Random(2)
    for i in range(400):
        f, out, _ = filtered()
        want = b""
        for _ in range(8):
            req = bytes(rng.choice(b"abc") for _ in range(rng.choice((1, 2, 3, 5, 30))))
            answer = bytes(rng.choice(b"xyz") for _ in range(rng.randint(1, 9)))
            f.sent(req, CHAR)
            kind = rng.random()
            f.feed(b"" if kind < 0.2 else req[:-1] + b"#" if kind < 0.4 else req)
            f.feed(answer)
            want += answer
        f.reset()
        got = bytes(b for b in out if b in b"xyz")
        assert got == want, (i, got, want)
    print("400 random lines with bad echoes: every answer whole  OK")


async def test_slow_lines():
    # 50 baud: a character takes 0.2 s
    f, out, _ = filtered()
    f.sent(b"PING1\r", 0.12)
    for b in b"PING1\r":
        await asyncio.sleep(0.12)
        f.feed(bytes([b]))
    assert f._hold_s > 0.3 and not out, bytes(out)
    # a line slower than its baud rate says: the time goes on while the echo comes in
    late, E.ECHO_LATE_S = E.ECHO_LATE_S, 0.1
    try:
        f, out, _ = filtered()
        data = random.Random(1).randbytes(640)
        f.sent(data, 0.0001)
        for i in range(0, 640, 64):
            await asyncio.sleep(0.03)
            f.feed(data[i:i + 64])
        assert not out and f.missed == 0, len(out)
    finally:
        E.ECHO_LATE_S = late
    print("slow lines: the echo of 50 baud, and one later than its line time  OK")


async def test_pause_in_an_echo():
    """An adapter that pauses in the middle of an echo, after a piece of any length."""
    data = random.Random(1).randbytes(200)
    for piece in (1, 2, 3, 4, 9):
        f, out, echoes = filtered()
        f.sent(data, CHAR)
        f.feed(data[:60])
        f.feed(data[60:60 + piece])
        await asyncio.sleep(0.2)
        f.feed(data[60 + piece:] + b"answer")
        assert bytes(out) == b"answer" and bytes(echoes) == data, (piece, len(out))
        assert (f.taken, f.missed, f._waiting) == (200, 0, 0), (piece, f.taken, f.missed)
    print("a pause after a short piece of an echo: the rest is still the echo  OK")


async def test_cost():
    """What the device sends while many echoes are due, also bytes they all begin with."""
    for data in (random.Random(3).randbytes(4096), b"\x02" * 4096):
        f, out, _ = filtered()
        for i in range(40):
            f.sent(b"\x02" + random.Random(i).randbytes(20), 0.001)
        tries, begins = [0], f._begins

        def counted(got, at, begins=begins, tries=tries):
            tries[0] += 1
            return begins(got, at)
        f._begins = counted
        f.feed(data)
        f.reset()
        assert bytes(out) == data and tries[0] <= 32, tries
    print("4 KB of the device's with 40 echoes due: only possible beginnings compared  OK")


async def test_purge():
    from ser2netweb.engine.protocols.base import PortCommand
    r = MappingRunner(raw("on"))
    r.mapping.network.protocol = "rfc2217"
    port, seen = Port(echoes=False), Seen()
    r._link.attach(port.reader, port)
    r.add_monitor(seen)
    c = _ClientConn(r, asyncio.StreamReader(), port, "10.0.0.5", 1)
    done = []
    c._session = types.SimpleNamespace(take_net_out=lambda: b"")
    c._parts.extend([b"hello", PortCommand(lambda: done.append(1), purge=True)])
    await c._carry_out()
    assert done and not r._echo._due
    r._echo.feed(b"hello")      # (now it can only be the device's)
    assert bytes(seen.data) == b"hello", bytes(seen.data)
    # other commands leave the echo expected: a setting with a query after it (one read)
    from ser2netweb.engine.protocols.rfc2217 import Rfc2217Session

    def option(command, value):
        return b"\xff\xfa\x2c" + bytes([command]) + value + b"\xff\xf0"
    query, rts = option(1, bytes(4)), option(5, b"\x0b")
    for sent, purges in ((rts + query, 0), (rts + option(11, b"\xff"), 0), (option(12, b"\x01"), 1),
                         (option(12, b"\x03"), 1), (option(12, b"\x09"), 0)):
        session = Rfc2217Session(types.SimpleNamespace(
            port="x", baudrate=9600, bytesize=8, parity="N", stopbits=1, xonxoff=False,
            rtscts=False, dsrdtr=False, cts=True, dsr=True, ri=False, cd=True,
            break_condition=False, dtr=True, rts=True))
        session.from_network_parts(b"\xff\xfb\x2c")
        parts = session.from_network_parts(b"hello" + sent)
        assert sum(getattr(p, "purge", False) for p in parts) == purges, (sent, parts)
    r._echo.sent(b"hello", CHAR)
    c._parts.append(PortCommand(lambda: None))
    await c._carry_out()
    assert len(r._echo._due) == 1
    print("RFC 2217 PURGE-DATA: no echo is waited for any more  OK")


class Port:
    """A serial port whose adapter returns what is written, then answers."""

    def __init__(self, answer=b"", echoes=True):
        self.reader = asyncio.StreamReader()
        self.answer, self.echoes, self.written = answer, echoes, bytearray()

    def write(self, data):
        self.written += data
        if self.echoes:
            self.reader.feed_data(bytes(data))
        if self.answer:
            self.reader.feed_data(self.answer)

    def is_closing(self):
        return False

    async def drain(self):
        pass


class Seen:
    def __init__(self):
        self.data, self.items = bytearray(), []

    def feed(self, data):
        self.data += data

    def feed_traffic(self, direction, data):
        self.items.append((direction, bytes(data)))

    def close(self):
        pass


def raw(echo):
    return MappingConfig.from_dict({
        "name": "raw", "serial": {"port": "/dev/ttyX", "baudrate": 115200,
                                  "advanced": {"local_echo": echo}},
        "network": {"port": 4001, "bind_ip": "127.0.0.1"}})


async def test_raw_mapping():
    for setting, want in (("on", b"ANSWER"), ("auto", b"askANSWER"), ("off", b"askANSWER")):
        r = MappingRunner(raw(setting))
        port, seen = Port(b"ANSWER"), Seen()
        r._link.attach(port.reader, port)
        r.add_monitor(seen)
        reading = asyncio.create_task(r._serial_read_loop(port.reader))
        assert await r.serial_write(b"ask", "client x")
        for _ in range(200):
            if len(seen.data) >= len(want):
                break
            await asyncio.sleep(0.01)
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
        assert bytes(seen.data) == want, (setting, bytes(seen.data))
        assert r.status.bytes_in == len(want), (setting, r.status.bytes_in)
        assert r.status.as_dict()["echo"] is (True if setting == "on" else None)
    # an adapter's echo is no answer of the device (the no-data alarm)
    r = MappingRunner(raw("on"))
    port = Port()
    r._link.attach(port.reader, port)
    reading = asyncio.create_task(r._serial_read_loop(port.reader))
    await r.serial_write(b"ask", "client x")
    await asyncio.sleep(0.05)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert r.status.bytes_in == 0 and r._echo.taken == 3, r.status.bytes_in
    print("raw mapping: on leaves the echo out, auto and off pass it on  OK")


async def test_serial_bridge():
    m = MappingConfig.from_dict({
        "name": "sb", "kind": "serialbridge", "serial": {"port": "/dev/ttyA"},
        "serial_b": {"port": "/dev/ttyB", "advanced": {"local_echo": "on"}}})
    r = MappingRunner(m)
    a, b = Port(echoes=False), Port(b"pong")
    r._pair_echo = {"B": E.EchoFilter(lambda d: r._pair_passed(a, "B>A", d),
                                      lambda d: r._pair_echoed("B", d))}
    tasks = [asyncio.create_task(r._pump_serial_pair(a.reader, b, "A>B")),
             asyncio.create_task(r._pump_serial_pair(b.reader, a, "B>A"))]
    a.reader.feed_data(b"ping")
    for _ in range(200):
        if a.written:
            break
        await asyncio.sleep(0.01)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert (bytes(b.written), bytes(a.written)) == (b"ping", b"pong"), bytes(a.written)
    print("serial bridge: B's echo does not go back to A  OK")


def test_setting():
    assert MappingConfig().serial.advanced.local_echo == "auto"
    m = raw("maybe")    # (a hand-edited file still loads and runs)
    m.validate()
    assert local_echo(m.serial) == "auto"
    try:
        m.validate_input()
        raise AssertionError("local_echo 'maybe' accepted")
    except ConfigError as e:
        assert "auto, on, off" in str(e), e
    for value in ("auto", "on", "off"):
        raw(value).validate_input()
    from ser2netweb.web.api import mapping_schemas
    spec = mapping_schemas()["SerialAdvanced"]["properties"]["local_echo"]
    assert spec["enum"] == ["auto", "on", "off"] and spec["default"] == "auto", spec
    print("the setting: auto | on | off; another stored value reads as auto  OK")


async def main():
    await test_filter()
    await test_filter_damaged_and_late()
    await test_damaged_anywhere()
    await test_filter_random()
    await test_after_a_lost_echo()
    await test_never_the_devices()
    await test_slow_lines()
    await test_pause_in_an_echo()
    await test_cost()
    await test_purge()
    await test_raw_mapping()
    await test_serial_bridge()
    test_setting()
    print("\nPASS: LOCAL ECHO")


if __name__ == "__main__":
    asyncio.run(main())
