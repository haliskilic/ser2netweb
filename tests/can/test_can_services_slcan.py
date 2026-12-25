"""The SLCAN service (ser2netweb/can/services/slcan.py) at its edges:

  * the frame lines: seeded round trips (classic, remote, 29-bit, CAN FD with and without
    the bit rate switch, time stamps) and seeded garbage lines, which parse to a frame
    that writes back as the same line or are refused with ValueError, nothing else;
  * the SJA1000 acceptance filter against a model written from the data sheet (single
    and dual filter mode, 11- and 29-bit, remote frames, 0..2 data bytes), seeded;
  * the commands not covered elsewhere: M1 / M0 (the next O listens only), W1 / W0,
    X1 / U, A0 / A1 against the bus's one-shot mode, S / Y when the adapter does not say
    what it runs;
  * F, the status flags: error warning, error passive with the transmission stuck,
    bus-off, a data overrun (frames a slow client lost) reported once;
  * a long burst of commands: F answered without building the bus's whole status, and the
    event loop has its turn between the parts read;
  * frames queued for a client that the bus did not send (flushed) counted as errors;
    frames for a closed channel not written.

On the simulated bus, sockets on 127.0.0.1. Run: python3 tests/can/test_can_services_slcan.py
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tests._server import free_port
from tests.can.test_can_services import Bench, _wait, connect, read_until, service, slcan_cmd

from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_RTR_FLAG, F_BRS, F_FD,
                                  FD_LENGTHS, Frame)
from ser2netweb.can.services import base
from ser2netweb.can.services import slcan as slc
from ser2netweb.can.sim import SimNode

RATE = 125000
SEED = int(os.environ.get("SER2NETWEB_TEST_SEED", "20261218"))


def _frame(can_id, data=b"", flags=0, length=None, ts=0):
    return Frame(1, ts, 0, can_id, flags, len(data) if length is None else length, data, 0)


def _random_frame(rng):
    ext = rng.random() < 0.5
    can_id = rng.randrange(1 << 29) if ext else rng.randrange(1 << 11)
    if ext:
        can_id |= CAN_EFF_FLAG
    kind = rng.choice(("data", "remote", "fd", "fd-brs"))
    if kind == "remote":
        return _frame(can_id | CAN_RTR_FLAG, b"", length=rng.randrange(9))
    if kind == "data":
        return _frame(can_id, rng.randbytes(rng.randrange(9)))
    flags = F_FD | (F_BRS if kind == "fd-brs" else 0)
    return _frame(can_id, rng.randbytes(rng.choice(FD_LENGTHS)), flags)


# ---------------------------------------------------------------------------- lines
def test_line_round_trips():
    rng = random.Random(SEED)
    for i in range(2000):
        f = _random_frame(rng)
        stamps = rng.random() < 0.3
        f = f._replace(ts=rng.randrange(1 << 62)) if stamps else f
        line = slc.frame_line(f, stamps)
        assert line.endswith(b"\r") and line.isascii(), (SEED, i, line)
        text = line[:-1].decode()
        if stamps:
            assert int(text[-4:], 16) == (f.ts // 1_000_000) % 60000, (SEED, i, text)
            text = text[:-4]
        try:
            req = slc.parse_frame(text)
            got = (req.can_id, req.flags, req.length, req.data)
            assert got == (f.can_id, f.flags, f.length, f.data), (SEED, i, text, got, f)
            assert slc.parse_frame(text[0] + text[1:].lower()) == req, (SEED, i, text)
        except AssertionError:
            print(f"seed {SEED}, case {i}")
            raise
    # refused: what the letter's form does not allow
    for bad, why in (("r1239", "malformed remote frame"), ("r1231AA", "malformed remote frame"),
                     ("t1239" + "00" * 9, "DLC out of range"), ("t12", "malformed frame"),
                     ("T1234567", "malformed frame"), ("t12G0", "malformed frame"),
                     ("t8000", "identifier out of range"),
                     ("T200000000", "identifier out of range"),
                     ("t1232AABB00", "the data does not match the DLC"),
                     ("d1239" + "0" * 23, "the data does not match the DLC"),
                     ("t1231ZZ", "the data does not match the DLC")):
        try:
            slc.parse_frame(bad)
        except ValueError as e:
            assert str(e) == why, (bad, e)
        else:
            raise AssertionError(f"accepted {bad}")
    print(f"SLCAN lines: 2000 seeded frames written and read back (seed {SEED}), refusals  OK")


def test_garbage_lines():
    """Valid lines with a few characters changed, dropped or added: each one is refused
    with ValueError or read as a frame that writes back as the same line."""
    rng = random.Random(SEED + 1)
    alphabet = "0123456789abcdefABCDEFgxyZ \x00\xff\u0661"
    parsed = 0
    for i in range(8000):
        line = list(slc.frame_line(_random_frame(rng)).decode()[:-1])
        for _ in range(rng.randrange(0, 4)):
            pos = rng.randrange(len(line) + 1)
            how = rng.choice(("change", "drop", "add"))
            if how == "add" or pos == len(line):
                line.insert(pos, rng.choice(alphabet))
            elif how == "drop" and pos:
                del line[pos]
            elif pos:
                line[pos] = rng.choice(alphabet)
        line = "".join(line)
        try:
            req = slc.parse_frame(line)
        except ValueError:
            continue
        except Exception as e:      # (anything else is a bug)
            raise AssertionError(f"seed {SEED + 1}, case {i}: {line!r} raised {e!r}") from e
        parsed += 1
        f = _frame(req.can_id, req.data, req.flags, req.length)
        assert slc.frame_line(f).decode()[:-1] == line[0] + line[1:].upper(), \
            (SEED + 1, i, line)
    assert 800 < parsed < 7600, parsed
    print(f"SLCAN lines: 8000 seeded mangled lines refused or read exactly ({parsed} "
          f"frames; seed {SEED + 1})  OK")


# ---------------------------------------------------------------------------- filter
def _model(code, mask, single, f):
    """The SJA1000's acceptance filter as its data sheet draws it: bit 31 is ACR0.7; a
    frame bit is compared where its filter puts it, a mask bit 1 means don't care; data
    bytes a frame does not have (remote, short) are not compared."""
    rtr = bool(f.can_id & CAN_RTR_FLAG)
    data = b"" if rtr else f.data

    def bits(value, width):
        return [(value >> (width - 1 - k)) & 1 for k in range(width)]

    def passes(placed):                    # [(position 31..0, frame bit)]
        return all((mask >> pos) & 1 or ((code >> pos) & 1) == b for pos, b in placed)

    def at(top, values):
        return [(top - k, b) for k, b in enumerate(values)]

    if f.can_id & CAN_EFF_FLAG:
        ident = bits(f.can_id & CAN_EFF_MASK, 29)
        if single:
            return passes(at(31, ident + [int(rtr)]))
        return passes(at(31, ident[:16])) or passes(at(15, ident[:16]))
    ident = bits(f.can_id & 0x7FF, 11) + [int(rtr)]
    if single:
        placed = at(31, ident)
        if data:
            placed += at(15, bits(data[0], 8))
        if len(data) > 1:
            placed += at(7, bits(data[1], 8))
        return passes(placed)
    one = at(31, ident)
    if data:
        one += at(19, bits(data[0] >> 4, 4)) + at(3, bits(data[0] & 0x0F, 4))
    return passes(one) or passes(at(15, ident))


def test_acceptance_filter_model():
    rng = random.Random(SEED + 2)
    hits = {True: 0, False: 0}
    for i in range(10000):
        f = _random_frame(rng)
        if f.flags & F_FD:
            f = _frame(f.can_id, f.data[:rng.randrange(3)])
        single = rng.random() < 0.5
        code = rng.randrange(1 << 32)
        # masks with few "don't care" bits (else nearly everything passes)
        mask = 0
        for _ in range(rng.randrange(0, 40)):
            mask |= 1 << rng.randrange(32)
        if rng.random() < 0.3:     # ... and codes that match the frame in places
            code = (code & mask) | (_model_code(f, single) & ~mask & 0xFFFFFFFF)
        want = _model(code, mask, single, f)
        got = slc.accepts(code, mask, single, f)
        assert got == want, (SEED + 2, i, hex(code), hex(mask), single, f)
        hits[got] += 1
    assert hits[True] > 1000 and hits[False] > 1000, hits
    assert slc.accepts(0, 0xFFFFFFFF, True, _frame(0x123))
    print(f"SLCAN acceptance filter: 10000 seeded cases agree with the data sheet's model "
          f"({hits[True]} pass, {hits[False]} not; seed {SEED + 2})  OK")


def _model_code(f, single):
    """An acceptance code that the frame matches where it is compared."""
    rtr = 1 if f.can_id & CAN_RTR_FLAG else 0
    data = b"" if rtr else f.data
    if f.can_id & CAN_EFF_FLAG:
        bits = ((f.can_id & CAN_EFF_MASK) << 3) | (rtr << 2)
        return bits if single else (bits >> 16) << 16 | (bits >> 16)
    ident = f.can_id & 0x7FF
    word = (ident << 21) | (rtr << 20)
    if single:
        word |= (data[0] << 8 if data else 0) | (data[1] if len(data) > 1 else 0)
        return word
    head = (ident << 5) | (rtr << 4)          # 16 bits: ID.10..0, RTR, 4 spare
    word = (head << 16) | (head & 0xFFF0)
    if data:
        word |= (data[0] >> 4) << 16 | (data[0] & 0x0F)
    return word


# ---------------------------------------------------------------------------- commands
def test_commands_and_modes():
    bench = Bench("slc-modes", {"slcan": service(free_port(), tx=True)})
    try:
        s = connect(bench.port("slcan"))
        # M1: the next O listens only; M0: normal again
        slcan_cmd(s, b"M1", b"\r")
        slcan_cmd(s, b"O", b"\r")
        assert bench.snapshot()["slcan"]["clients"][0]["open"] == "listen-only"
        slcan_cmd(s, b"t1231AA", b"\x07")
        slcan_cmd(s, b"C", b"\r")
        slcan_cmd(s, b"M0", b"\r")
        # polling and the like: accepted where they change nothing here
        for cmd, want in ((b"X1", b"\r"), (b"X0", b"\x07"), (b"U1", b"\r"), (b"P", b"\x07"),
                          (b"A1", b"\r"), (b"A0", b"\x07"), (b"W2", b"\x07"), (b"M2", b"\x07"),
                          (b"Z2", b"\x07"), (b"S10", b"\x07"), (b"Sx", b"\x07")):
            slcan_cmd(s, cmd, want)
        # W1: single filter mode; an 11-bit identifier and its first data byte
        slcan_cmd(s, b"W1", b"\r")
        slcan_cmd(s, b"M" + b"%08X" % ((0x321 << 21) | (0x5A << 8)), b"\r")
        slcan_cmd(s, b"m" + b"%08X" % 0x000F0FFF, b"\r")      # (the data byte's low nibble)
        slcan_cmd(s, b"O", b"\r")
        assert bench.snapshot()["slcan"]["clients"][0]["acceptance"] == \
            "%08X/000F0FFF" % ((0x321 << 21) | (0x5A << 8))
        for can_id, data in ((0x321, b"\x5A\x01"), (0x321, b"\x6A"), (0x320, b"\x5A"),
                             (0x321, b"\x53\xFF"), (0x321, b"")):
            bench.peer.send(can_id, data)
        lines = read_until(s, lambda b: b.count(b"\r") >= 3).split(b"\r")
        assert [x for x in lines if x] == [b"t32125A01", b"t321253FF", b"t3210"], lines
        # W0: dual mode again (the same code now reads as two filters)
        slcan_cmd(s, b"C", b"\r")
        slcan_cmd(s, b"W0", b"\r")
        assert not bench.loop.call(lambda: bench.svc("slcan").clients[0].single)
        # frames for a channel that is closed are not written
        c = bench.svc("slcan").clients[0]
        out = c.frames_out
        assert bench.loop.call(c.frames, [_frame(0x321, b"\x5A")]) == b""
        assert c.frames_out == out
        s.close()
    finally:
        bench.close()
    bench = Bench("slc-oneshot", {"slcan": service(free_port())}, fd=True, one_shot=True)
    try:
        s = connect(bench.port("slcan"))
        slcan_cmd(s, b"A0", b"\r")
        slcan_cmd(s, b"A1", b"\x07")
        # the adapter does not say what it runs: the bus's settings answer
        hub = bench.hub
        real = hub.link
        hub.link = lambda: dataclasses.replace(real(), settings=None)
        try:
            slcan_cmd(s, b"S4", b"\r")
            slcan_cmd(s, b"S6", b"\x07")
            slcan_cmd(s, b"Y2", b"\r")
            slcan_cmd(s, b"Y5", b"\x07")
            slcan_cmd(s, b"A0", b"\r")
        finally:
            del hub.link
        s.close()
    finally:
        bench.close()
    print("SLCAN: M1 / M0 listen only, W1 single filter mode (identifier and data bytes), "
          "W0, X / U / P / A against one-shot, S / Y from the bus's settings  OK")


def _flags(s):
    reply = slcan_cmd(s, b"F")
    assert reply.startswith(b"F") and reply.endswith(b"\r") and len(reply) == 4, reply
    return int(reply[1:3], 16)


def test_status_flags():
    bench = Bench("slc-status", {"slcan": service(free_port(), tx=True)}, restart_ms=0)
    try:
        s = connect(bench.port("slcan"))
        slcan_cmd(s, b"O", b"\r")
        assert _flags(s) == 0
        # error warning (as the adapter reports it)
        hub = bench.hub
        real = hub.link
        hub.link = lambda: dataclasses.replace(real(), state="error-warning")
        try:
            assert _flags(s) == slc.F_WARNING
        finally:
            del hub.link
        # nobody acknowledges: error passive, and the frame in flight gets stuck
        bench.peer.set_online(False)
        slcan_cmd(s, b"t1001AA", b"z\r")
        slcan_cmd(s, b"t1011BB", b"z\r")
        slcan_cmd(s, b"t1021CC", b"z\r")
        assert _wait(lambda: hub.link().state == "error-passive" and
                     hub.snapshot()["tx"]["stuck"])
        assert _flags(s) == slc.F_WARNING | slc.F_PASSIVE | slc.F_TX_FULL
        # an operator flushes the queue: the client's frames were not sent, counted
        before = bench.svc("slcan").errors
        op = hub.open_session("api", "ops", "operator", "", True, None)
        hub.flush(op)
        hub.close_session(op)
        assert _wait(lambda: bench.svc("slcan").errors == before + 3), \
            (before, bench.snapshot()["slcan"])
        assert bench.snapshot()["slcan"]["clients"][0]["errors"] == 3
        # a node at another bit rate destroys every attempt: bus-off (no restart)
        bench.peer.set_online(True)
        spoiler = SimNode(bench.name, "spoiler", RATE * 2)
        try:
            slcan_cmd(s, b"t1031DD", b"z\r")
            assert _wait(lambda: hub.link().state == "bus-off")
            flags = _flags(s)
            assert flags & 0xFD == slc.F_WARNING | slc.F_PASSIVE | slc.F_BUS_ERROR, hex(flags)
        finally:
            spoiler.close()
        s.close()
    finally:
        bench.close()
    print("SLCAN F: error warning, error passive with the transmission stuck, bus-off; "
          "frames the bus flushed counted as errors  OK")


def test_burst_of_commands():
    """64 KiB of F and of frames at once: the event loop goes on in between."""
    bench = Bench("slc-burst", {"slcan": service(free_port(), tx=True)})
    try:
        s = connect(bench.port("slcan"))
        slcan_cmd(s, b"V", b"V1010\r")
        client = bench.loop.call(lambda: bench.svc("slcan").clients[0])
        hub, asked = bench.hub, []
        real = hub.snapshot

        def snapshot(*args, **kw):
            asked.append(1)
            return real(*args, **kw)

        async def turns(burst, answers):
            """The turns of the event loop until the burst is answered."""
            done, count, out = asyncio.Event(), 0, [0]
            send = client.send

            def counted(data):
                out[0] += 1
                send(data)
                if out[0] == answers:
                    done.set()
            client.send = counted
            try:
                client.reader.feed_data(burst)
                deadline = time.monotonic() + 60
                while not done.is_set():
                    assert time.monotonic() < deadline, (out[0], answers)
                    count += 1
                    await asyncio.sleep(0)
            finally:
                del client.send
            return count
        hub.snapshot = snapshot
        try:
            n = 32 * 1024
            got = bench.loop.run(turns(b"F\r" * n, n), 90)
            assert not asked, f"the whole status built {len(asked)} times for {n} F"
            assert got >= 16, f"64 KiB of F: {got} turn(s) of the event loop"
            n = 64 * 1024 // 6          # (refused: the channel is closed)
            got = bench.loop.run(turns(b"t1000\r" * n, n), 90)
            assert got >= 16, f"64 KiB of frames: {got} turn(s) of the event loop"
        finally:
            del hub.snapshot
        s.close()
    finally:
        bench.close()
    print("SLCAN: 64 KiB of commands at once leave the event loop its turns; F does not "
          "build the bus's status  OK")


def test_overrun_flag():
    """A client that reads slower than frames come loses the oldest (its sink is full):
    F reports a data overrun once."""
    old = base.SINK_FRAMES
    base.SINK_FRAMES = 3
    bench = Bench("slc-overrun", {"slcan": service(free_port())})
    gate = threading.Event()
    try:
        s = connect(bench.port("slcan"))
        slcan_cmd(s, b"O", b"\r")
        assert _wait(lambda: [x for x in bench.hub.snapshot()["sessions"]
                              if x["kind"] == "slcan" and not x["filters"]])
        # the service's loop is held while 8 frames come: 5 of them are lost
        bench.loop.loop.call_soon_threadsafe(gate.wait, 10)
        for i in range(8):
            bench.peer.send(0x200 + i, bytes([i]))
        assert _wait(lambda: [x for x in bench.hub.snapshot()["sessions"]
                              if x["kind"] == "slcan"][0]["rx_frames"] == 8)
        gate.set()
        lines = read_until(s, lambda b: b.count(b"\r") >= 3).split(b"\r")
        assert [x for x in lines if x] == [b"t2051" + b"05", b"t2061" + b"06",
                                           b"t2071" + b"07"], lines
        assert _flags(s) == slc.F_OVERRUN
        assert _flags(s) == 0, "reported once"
        assert bench.snapshot()["slcan"]["clients"][0]["lost"] == 5
        s.close()
        assert _wait(lambda: bench.snapshot()["slcan"]["lost"] == 5)
    finally:
        gate.set()
        base.SINK_FRAMES = old
        bench.close()
    print("SLCAN F: a data overrun (frames lost by a slow client) reported once, counted  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_line_round_trips()
    test_garbage_lines()
    test_acceptance_filter_model()
    test_commands_and_modes()
    test_status_flags()
    test_burst_of_commands()
    test_overrun_flag()
    print("\nPASS: the SLCAN service at its edges")


if __name__ == "__main__":
    main()
