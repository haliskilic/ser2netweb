"""The Modbus gateway's bus when a request is not answered in time, and who may use it.

On an in-memory bus (tests/_modbus_edge.py) unless said otherwise. Checks:
  * a reply that comes later than the response timeout and the quiet time after it is not
    taken for the next read's, by the poll and for Modbus/TCP masters, with a slave that
    queues requests and with one that loses them while it is busy; the read is made again,
    the log says so; a unit that is simply dead costs one response timeout per request;
  * a write is never sent twice: an exception that may be an earlier write's does not count
    while the write's own reply may still come, and a pulse's false always follows;
  * an adapter that echoes what is sent: once seen, the echo of a single write (FC5, FC6,
    FC22) is not taken for the slave's reply; without an echo nothing changes; a read of
    register 512 is not answered by its own echo;
  * ... also where nothing has been read yet: before the first single write on an open port
    the point is read once, and with write-only points alone a write, a pulse's false and a
    safe value that a dead unit did not get are reported as not answered;
  * a read made twice whose own first answer comes later still: not the next read's value;
  * a stop: a pulse's false (or the write under way) is the next request on the bus, however
    many masters wait, and does not go out into the reply to a poll;
  * sockets: a master that closed its connection while its request waits takes no place
    (max connections 1); one that only closed its sending side still gets its answer;
  * a read-only gateway refuses a read request longer than its function has (exception 03),
    and many requests answered without the bus leave the event loop its turns.

Run: python3 tests/modbus/test_modbus_late_replies.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT  # noqa: F401  (sys.path setup)
from tests._modbus_edge import Device, edge, until
from tests.modbus import test_modbus_gateway as g

from ser2netweb.engine import modbus

ON, OFF = modbus.write_single_coil_pdu(0, True), modbus.write_single_coil_pdu(0, False)
PUMP = {"name": "pump", "unit": 1, "fn": 1, "address": 0, "dtype": "bool", "writable": True,
        "poll": False}


class Busy:
    """Whether the slave is still answering: from each request until its reply is out. (Not
    reckoned from the loop's time: where that ticks in 15.6 ms steps, on Windows before Python
    3.13, a timer ends up to a tick before its time by that clock, with the reply out.)"""

    def __init__(self):
        self.answers = 0

    def __bool__(self):
        return self.answers > 0

    def until(self, delay):
        """One more answer, out in ``delay`` seconds (call it before the reply is
        scheduled, with the same delay)."""
        self.answers += 1
        asyncio.get_running_loop().call_later(delay, self._out)

    def _out(self):
        self.answers -= 1


class SlowOnce:
    """Register N holds N. One answer (the first to a read of ``slow_at``) takes ``slow``
    seconds; what comes meanwhile is queued, or lost."""

    def __init__(self, slow_at, slow, queues=True, normal=0.01):
        self.slow_at, self.slow, self.queues, self.normal = slow_at, slow, queues, normal
        self.free, self.done, self.busy = 0.0, False, Busy()

    def __call__(self, unit, pdu):
        now = asyncio.get_running_loop().time()
        if self.busy and not self.queues:
            return []
        address, count = int.from_bytes(pdu[1:3], "big"), int.from_bytes(pdu[3:5], "big")
        slow = address == self.slow_at and not self.done
        self.done = self.done or slow
        self.free = max(self.free, now) + (self.slow if slow else self.normal)
        self.busy.until(self.free - now)
        return [(self.free - now, g.regs_reply(unit, count, base=address))]


async def test_late_reads():
    for queues in (True, False):
        logs = []
        points = [{"name": f"r{a}", "unit": 1, "fn": 3, "address": a} for a in range(100, 110)]
        # the quiet time after a request without a reply is min(0.25 s, the timeout): the
        # answer to r102 comes while the read of r103 waits for its own
        r, _bus, _c = edge(points, SlowOnce(102, 0.5, queues), logs=logs, timeout=0.2)
        await r._poll_unit(r._units[1])
        got = {p["name"]: p["value"] for p in r.status.points or r._last.values()}
        assert got["r102"] is None, got
        wrong = {k: v for k, v in got.items() if v is not None and v != int(k[1:])}
        assert not wrong and sum(v is not None for v in got.values()) >= 8, (queues, wrong, got)
        assert any("dropped and the request sent again" in m for m in logs), logs
    print("poll: a very late reply is never another point's value (queueing and losing "
          "slave)  OK")

    r, _bus = g.memory_gateway(SlowOnce(100, 0.5), timeout=0.2)
    first, *rest = await asyncio.gather(*(
        r._transaction(1, modbus.read_pdu(3, a, 1)) for a in (100, 200, 201, 202)))
    assert first == g.TIMEOUT_PDU, first
    assert [g.regs_of(x) for x in rest] == [[200], [201], [202]], rest
    print("masters: the next master's read gets its own register  OK")

    # a dead unit costs one timeout (and the quiet time) per request, and nothing twice
    r, bus = g.memory_gateway(timeout=0.1)
    for a in range(3):
        assert await r._transaction(9, modbus.read_pdu(3, a, 1)) == g.TIMEOUT_PDU
    assert len(bus.requests) == 3, bus.requests
    # ... and another unit is not affected
    bus.answer = SlowOnce(None, 0)
    assert g.regs_of(await r._transaction(1, modbus.read_pdu(3, 7, 1))) == [7]
    assert len(bus.requests) == 4, bus.requests
    # ... and once it answers, one read is made twice, the next ones once
    for a in (5, 6, 7):
        assert g.regs_of(await r._transaction(9, modbus.read_pdu(3, a, 1))) == [a]
    assert len(bus.requests) == 8, bus.requests
    print("a dead unit: one request each; back again: one read made twice  OK")


async def test_late_second_answer():
    """The answer to 100 is late, and so is the first of the two to 200: the read of 300
    does not get it."""
    delays = {(100, 1): 1.24, (200, 1): 0.8}   # (wide: the event loop may stall)
    seen, free = {}, [0.0]

    def line(unit, pdu):
        now, address = asyncio.get_running_loop().time(), int.from_bytes(pdu[1:3], "big")
        seen[address] = seen.get(address, 0) + 1
        free[0] = max(free[0], now) + delays.get((address, seen[address]), 0.01)
        return [(free[0] - now, g.regs_reply(unit, 1, base=address))]
    r, _bus = g.memory_gateway(line, timeout=0.6)
    assert g.regs_of(await r._transaction(1, modbus.read_pdu(3, 50, 1))) == [50]
    got = [await r._transaction(1, modbus.read_pdu(3, a, 1)) for a in (100, 200, 300, 301, 302)]
    assert got[0] == g.TIMEOUT_PDU, got
    assert [g.regs_of(x) for x in got[1:]] == [[200], [300], [301], [302]], got
    assert seen[300] == 2 and seen[302] == 1, seen
    # a value that differs with every read does not keep the reads doubled
    count = [0]

    def counter(unit, pdu):
        count[0] += 1
        return [] if count[0] == 2 else [(0.01, g.regs_reply(unit, 1, base=count[0]))]
    r, bus = g.memory_gateway(counter, timeout=0.1)
    for _ in range(12):
        await r._transaction(1, modbus.read_pdu(3, 0, 1))
    assert len(bus.requests) <= 12 + 4, len(bus.requests)
    print("a read's own first answer that comes late is not the next read's  OK")


async def test_late_exception():
    """The write to a coil the slave does not have is refused late; the pump's write that
    follows takes effect, and is off again after its pulse."""
    for lost in (False, True):  # (lost: the pump's own reply never comes)
        device, logs = Device(), []
        free = [0.0]

        def line(unit, pdu, device=device, free=free, lost=lost):
            now = asyncio.get_running_loop().time()
            lamp = pdu[:3] == b"\x05\x00\x05"
            free[0] = max(free[0], now) + (0.65 if lamp else 0.01)  # (the pump is written at 0.55 s)
            frame = device.reply(unit, pdu)
            if lamp:
                frame = modbus.rtu_wrap(unit, bytes([0x85, 2]))
            return [] if lost and pdu == ON else [(free[0] - now, frame)]
        r, bus, c = edge([dict(PUMP, name="lamp", address=5), dict(PUMP, pulse_ms=100)], line,
                         logs=logs, timeout=0.3)
        c.connected()
        c.deliver("plant/a/lamp/set", b"1")
        c.deliver("plant/a/pump/set", b"1")
        assert await until(lambda: c.payloads("plant/a/pump/set/result")), logs
        answer = c.payloads("plant/a/pump/set/result")[0]
        assert answer.startswith(b"error") if lost else answer == b"ok", (lost, answer)
        assert await until(lambda: device.coils.get(0) is False and not r._pulses, 5), logs
        sent = [p for _u, p in bus.requests]
        assert sent.count(ON) == 1 and OFF in sent, sent
    print("a late exception is not the next write's, and the pulse ends in false  OK")


async def test_echoing_adapter():
    def echo(unit, pdu):
        return (0.0, modbus.rtu_wrap(unit, pdu))
    read = modbus.read_pdu(3, 10, 1)
    writes = [modbus.write_single_register_pdu(10, 7), ON, bytes.fromhex("16000400f20025")]
    logs = []
    r, bus = g.memory_gateway(lambda u, p: [echo(u, p)], timeout=0.1, logs=logs)
    assert await r._transaction(9, read) == g.TIMEOUT_PDU
    for pdu in writes:
        assert await r._transaction(9, pdu) == bytes([pdu[0] | 0x80, 0x0B]), pdu
    # the slave refuses it; then it takes it (the reply is a second copy)
    bus.answer = lambda u, p: [echo(u, p), (0.02, modbus.rtu_wrap(u, bytes([p[0] | 0x80, 2])))]
    assert await r._transaction(1, writes[0]) == b"\x86\x02"
    device = Device()
    bus.answer = lambda u, p: [echo(u, p), (0.02, device.reply(u, p))]
    assert await r._transaction(1, writes[0]) == writes[0] and device.regs[10] == 7
    assert g.regs_of(await r._transaction(1, read)) == [7]
    assert sum("adapter echoes each request" in m for m in logs) == 1, logs
    # another adapter, without an echo: a read shows it, and writes work as ever
    bus.answer = device
    assert g.regs_of(await r._transaction(1, read)) == [7]
    assert await r._transaction(1, writes[0]) == writes[0]
    # FC3 of register 512, quantity 1: the echo reads like a reply with one register
    r, bus = g.memory_gateway(lambda u, p: [echo(u, p)], timeout=0.15)
    assert await r._transaction(9, modbus.read_pdu(3, 512, 1)) == g.TIMEOUT_PDU
    print("an adapter's echo is not a slave's reply to a write  OK")


async def test_echo_setting():
    """serial.advanced.local_echo on / off: no read looks for the echo; on takes it for one
    from the first request (FC8 too), off takes each reply as it comes; the log says when the
    line looks otherwise, and the trace and the history mark the echo."""
    def gateway(mode, answer, logs):
        r, bus = g.memory_gateway(answer, timeout=0.15, logs=logs)
        r.mapping.serial.advanced.local_echo = mode
        again = type(r)(r.mapping, logger=logs.append)
        again._link.attach(bus.reader, bus)
        logs.clear()
        return again, bus
    write, diag = modbus.write_single_register_pdu(10, 7), bytes.fromhex("080000a537")
    logs, device = [], Device()
    r, bus = gateway("on", lambda u, p: [(0.0, modbus.rtu_wrap(u, p))], logs)
    for pdu in (write, diag):
        assert await r._transaction(9, pdu) == bytes([pdu[0] | 0x80, 0x0B]), pdu
    seen = g.Recorder()
    r.add_monitor(seen)
    bus.answer = lambda u, p: [(0.0, modbus.rtu_wrap(u, p)), (0.02, modbus.rtu_wrap(u, p))]
    assert await r._transaction(1, write) == write
    assert await r._transaction(1, diag) == diag
    assert len(bus.requests) == 4, bus.requests     # (no read of its own)
    assert b"\xaa rx (echo) " + modbus.rtu_wrap(1, write) in seen.console, seen.console
    assert r.status.as_dict()["echo"] is True and not logs, logs
    bus.answer = device     # an adapter without an echo: the setting is wrong
    assert g.regs_of(await r._transaction(1, modbus.read_pdu(3, 10, 1))) == [0]
    assert await r._transaction(1, write) == b"\x86\x0b"
    assert sum("but no echo came" in m for m in logs) == 1, logs
    logs = []
    r, bus = gateway("off", Device(), logs)
    assert await r._transaction(1, write) == write
    assert [p for _u, p in bus.requests] == [write] and r.status.echo is False, bus.requests
    bus.answer = lambda u, p: [(0.0, modbus.rtu_wrap(u, p))]
    assert await r._transaction(1, modbus.read_pdu(3, 10, 1)) == g.TIMEOUT_PDU
    assert sum("echo setting says it does not" in m for m in logs) == 1, logs
    print("the echo setting: on from the first request, off without a look  OK")


async def test_echo_before_any_read():
    """Write-only points alone: no poll and no master shows that the adapter echoes."""
    for echoes in (True, False):
        for dead_from_start in (True, False):
            device, logs, dead = Device({10: 55}), [], [dead_from_start]

            def line(unit, pdu, device=device, dead=dead, echoes=echoes):
                parts = [(0.0, modbus.rtu_wrap(unit, pdu))] if echoes else []
                return parts if dead[0] else [*parts, (0.02, device.reply(unit, pdu))]
            points = [dict(PUMP, pulse_ms=150),
                      {"name": "sp", "unit": 1, "fn": 3, "address": 10, "writable": True,
                       "poll": False, "safe_value": 0, "safe_after_s": 1}]
            r, bus, c = edge(points, line, logs=logs, timeout=0.2)
            c.connected()
            c.deliver("plant/a/pump/set", b"1")
            assert await until(lambda c=c: c.payloads("plant/a/pump/set/result")), logs
            answer = c.payloads("plant/a/pump/set/result")[0]
            assert answer.startswith(b"error") if dead_from_start else answer == b"ok", (
                echoes, answer)
            assert [p[0] for _u, p in bus.requests[:2]] == [1, 5], bus.requests
            dead[0] = True
            c.lost()
            assert await until(lambda logs=logs: any("safe value of 'sp' not written" in m
                                                     for m in logs)), (echoes, logs)
            assert await until(lambda logs=logs: any("false could not be written" in m
                                                     for m in logs)), (echoes, logs)
            assert not any("wrote 'sp'" in m or "'pump' = False" in m for m in logs), logs
            # (one read on this port, however many writes)
            assert sum(p[0] in (1, 3) for _u, p in bus.requests) == 1, bus.requests
            assert any("adapter echoes" in m for m in logs) == echoes, logs
            await asyncio.wait_for(r.stop(), 20)
    # a master's write; the next one, and a broadcast, without a read before it
    device = Device()
    r, bus = g.memory_gateway(device)
    write = modbus.write_single_register_pdu(10, 7)
    await r._transaction(0, write)
    assert [p for _u, p in bus.requests] == [write], bus.requests
    for _ in range(2):
        assert await r._transaction(1, write) == write
    assert [p for _u, p in bus.requests] == [write, modbus.read_pdu(3, 10, 1), write, write]
    print("an echo is noticed before the first write, with write-only points too  OK")


async def test_noise_instead_of_an_answer():
    """The read that looks for an echo gets a stray byte and no reply: the adapter counts as
    one without an echo, and the next writes don't look again."""
    def answer(unit, pdu):
        return [(0.01, b"\0" if pdu[0] == 3 else modbus.rtu_wrap(unit, pdu))]
    r, bus = g.memory_gateway(answer, timeout=0.2)
    write = bytes.fromhex("0600010003")
    for _ in range(3):
        reply, _took = await g.timed(r._transaction(1, write))
        assert reply == write, reply
    sent = [pdu[0] for _unit, pdu in bus.requests]
    assert sent == [3, 6, 6, 6], sent
    print("a stray byte instead of the answer: looked for the echo once  OK")


async def test_stop_with_masters_waiting():
    device = Device()
    r, bus, c = edge([dict(PUMP, pulse_ms=60000)],
                     lambda u, p: device(u, p) if u == 1 else [], timeout=0.4)
    c.connected()
    c.deliver("plant/a/pump/set", b"1")
    assert await until(lambda: "pump" in r._pulses and device.coils[0])
    masters = [asyncio.create_task(r._transaction(9, modbus.read_pdu(3, i, 1)))
               for i in range(6)]
    await asyncio.sleep(0.05)
    before = len(bus.requests)
    await asyncio.wait_for(r.stop(), 10)
    assert device.coils[0] is False
    assert bus.requests[before] == (1, OFF), bus.requests[before:]
    assert len(bus.requests) == before + 1, bus.requests[before:]
    assert (await asyncio.gather(*masters))[1:] == [g.UNAVAILABLE_PDU] * 5
    print("stop: a pulse's false is the next request, before those of waiting masters  OK")


async def test_stop_during_poll():
    """The slave hears nothing while it is answering (half-duplex): the last write waits for
    the poll's reply."""
    for what in ("write", "pulse"):
        device, lost, busy = Device({10: 5}), [], Busy()

        def line(unit, pdu, device=device, lost=lost, busy=busy):
            if busy:
                lost.append(pdu)
                return []
            busy.until(0.1)
            return [(0.1, device.reply(unit, pdu))]
        points = [{"name": f"r{i}", "unit": 1, "fn": 3, "address": 100 + i} for i in range(5)]
        points += [{"name": "sp", "unit": 1, "fn": 3, "address": 10, "writable": True,
                    "poll": False}, dict(PUMP, pulse_ms=60000)]
        r, bus, c = edge(points, line, timeout=1.0)
        c.connected()
        if what == "pulse":
            c.deliver("plant/a/pump/set", b"1")
            assert await until(lambda: "pump" in r._pulses)
        r._poll_task = asyncio.create_task(r._poll_loop())
        polled = len(bus.requests)
        assert await until(lambda: len(bus.requests) > polled)  # (one has just gone out)
        if what == "write":
            c.deliver("plant/a/sp/set", b"77")
            await asyncio.sleep(0)
        await asyncio.wait_for(r.stop(), 10)
        assert not lost, (what, lost)
        if what == "write":
            assert device.regs[10] == 77 and c.payloads("plant/a/sp/set/result") == [b"ok"], c.got
        else:
            assert device.coils[0] is False
    # a poll that is cancelled with its request on the line: the next request waits for it
    r, bus = g.memory_gateway(lambda u, p: [(0.05, g.regs_reply(u, 1, base=p[2]))], timeout=0.3)
    task = asyncio.create_task(r._transaction(1, modbus.read_pdu(3, 1, 1)))
    await asyncio.sleep(0.02)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert g.regs_of(await r._transaction(1, modbus.read_pdu(3, 2, 1))) == [2]
    print("stop: the last write does not go out into the reply to a poll  OK")


async def test_gone_master():
    srv = await asyncio.start_server(g.fake_rtu_slave, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        async with g.running_gateway(port, options={"modbus_response_timeout_s": 1.5},
                                     max_connections=1) as (r, gw):
            _r1, w1 = await asyncio.open_connection("127.0.0.1", gw)
            w1.write(modbus.build_tcp_adu(1, g.SILENT_UNIT, g.READ_PDU))
            assert await until(r._bus_lock.locked)
            w1.close()
            assert await until(lambda: all(c.closing for c in r._clients), 1), "close not noticed"
            r2, w2 = await asyncio.open_connection("127.0.0.1", gw)
            assert await g.request(r2, w2, 2, g.RESPONSIVE_UNIT) == g.SLAVE_RESPONSE_PDU
            r3, w3 = await asyncio.open_connection("127.0.0.1", gw)  # (that one is there)
            assert await g.closed_by_gateway(r3), "a second master got in"
            w2.close()
            w3.close()
            assert await until(lambda: not r._clients)
            # a master that closes only its sending side still gets its answer
            r4, w4 = await asyncio.open_connection("127.0.0.1", gw)
            w4.write(modbus.build_tcp_adu(4, g.SILENT_UNIT, g.READ_PDU))
            w4.write_eof()
            assert (await g.read_tcp_adu(r4))[2] == g.TIMEOUT_PDU
            w4.close()
    finally:
        srv.close()
    print("a master that is gone takes no place; a half-closed one is answered  OK")


def test_read_request_lengths():
    whole = ["0100000001", "0200000001", "0300000001", "0400000001", "07", "0b", "0c", "11",
             "080000a537", "2b0e0100", "180001", "1407060004000100020000"[:18]]
    for text in whole:
        pdu = bytes.fromhex(text)
        assert modbus.is_read_request(pdu) and modbus.read_request_whole(pdu), text
        assert not modbus.read_request_whole(pdu + b"\0"), text
        assert len(pdu) == 1 or not modbus.read_request_whole(pdu[:-1]), text


async def test_read_only_and_flood():
    device, logs = Device(), []
    r, bus = g.memory_gateway(device, logs=logs)
    r.mapping.network.read_only = True
    server = await asyncio.start_server(r._on_client, "127.0.0.1", 0)
    try:
        mr, mw = await asyncio.open_connection("127.0.0.1",
                                               server.sockets[0].getsockname()[1])
        read = modbus.read_pdu(3, 0, 1)
        behind = modbus.rtu_wrap(1, read)[-2:] + modbus.rtu_wrap(
            1, modbus.write_single_register_pdu(10, 1234))
        assert await g.request(mr, mw, 1, 1, read + behind) == b"\x83\x03"
        assert not bus.requests, bus.requests
        assert any("refused FC3 of 15 bytes" in m and "exception 03" in m for m in logs), logs
        assert await g.request(mr, mw, 2, 1, read) == b"\x03\x02\x00\x00"

        # many writes at once, each refused without the bus: others get their turns between
        n, served, turns = 2000, [0], []
        refuse = r._refuse

        def counted(*a):
            served[0] += 1
            return refuse(*a)
        r._refuse = counted
        mw.write(modbus.build_tcp_adu(3, 1, modbus.write_single_register_pdu(1, 1)) * n)

        async def other():
            while served[0] < n:
                turns.append(served[0])
                await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.gather(other(), mr.readexactly(n * 9)), 20)
        longest = max(b - a for a, b in zip(turns, turns[1:] + [n], strict=True))
        assert longest <= 64, f"{longest} requests served without a turn for the others"
        mw.close()
    finally:
        server.close()
    print("read-only: a read with bytes behind it is refused; a flood leaves the event loop "
          "its turns  OK")


async def main():
    test_read_request_lengths()
    await test_late_reads()
    await test_late_second_answer()
    await test_late_exception()
    await test_echoing_adapter()
    await test_echo_setting()
    await test_echo_before_any_read()
    await test_noise_instead_of_an_answer()
    await test_stop_with_masters_waiting()
    await test_stop_during_poll()
    await test_gone_master()
    await test_read_only_and_flood()
    print("\nPASS: Modbus late replies, stops and masters")


if __name__ == "__main__":
    asyncio.run(main())
