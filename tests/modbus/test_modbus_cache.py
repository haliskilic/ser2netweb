"""options.modbus_cache_ms: a master's read answered from what was read a moment ago.

  * AnswerStore against a model: any part of a kept reply, registers and bits, is what the
    slave would have said; never put together from two replies, never older than the age;
  * the gateway: equal requests that wait for the line share one answer; the poll's reads
    count too; a write (a master's, MQTT's, one that got no reply) drops the unit's answers, a
    broadcast and a new port all; exceptions and missing replies are not kept, and nothing old
    is served for a unit that stopped answering; the unit map, a port that is gone;
  * the poll itself, MQTT's read-back and the form's test read always ask the slave;
  * counted in the status, /metrics and per master; off (the default): every read goes out.

Run: python3 tests/modbus/test_modbus_cache.py
"""
import asyncio
import os
import random
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tests._modbus_edge import Device, edge
from tests.modbus import test_modbus_gateway as g
from tests.modbus.test_modbus_unit_health import metrics_of
from ser2netweb.config import ConfigError, MappingConfig
from ser2netweb.engine import modbus, modbus_cache
from ser2netweb.engine import modbus_gateway as gw


def test_store():
    rng = random.Random(135)
    regs = [rng.randrange(65536) for _ in range(300)]
    bits = [rng.random() < 0.5 for _ in range(3000)]

    def slave(fn, start, count):
        if fn in (1, 2):
            packed = sum(b << i for i, b in enumerate(bits[start:start + count]))
            data = packed.to_bytes((count + 7) // 8, "little")
        else:
            data = b"".join(r.to_bytes(2, "big") for r in regs[start:start + count])
        return bytes([fn, len(data)]) + data

    def ask(fn, start, count):
        return bytes([fn]) + start.to_bytes(2, "big") + count.to_bytes(2, "big")
    hits = 0
    for _ in range(300):
        store = modbus_cache.AnswerStore(60)
        kept = []
        for _ in range(3):
            fn = rng.choice((1, 2, 3, 4))
            start, count = rng.randrange(100), rng.randint(1, 100)
            store.keep(1, ask(fn, start, count), slave(fn, start, count))
            kept.append((fn, start, start + count))
        for _ in range(20):
            fn, start, count = rng.choice((1, 2, 3, 4)), rng.randrange(120), rng.randint(1, 60)
            got = store.answer(1, ask(fn, start, count))
            covered = any(f == fn and a <= start and start + count <= b for f, a, b in kept)
            assert (got is not None) == covered, (kept, fn, start, count)
            assert got is None or got == slave(fn, start, count), (fn, start, count)
            hits += covered
            assert store.answer(2, ask(fn, start, count)) is None
    assert hits > 200, hits
    store = modbus_cache.AnswerStore(60)
    for i in range(500):
        store.keep(1, ask(3, i, 1), slave(3, i % 300, 1))
    assert len(store._kept[1, 3]) == modbus_cache.KEPT_PER_RANGE
    # what is no whole good reply is not kept, and an odd request gets nothing
    store = modbus_cache.AnswerStore(60)
    store.keep(1, ask(3, 0, 2), b"\x83\x02")
    store.keep(1, ask(3, 0, 2), b"\x03\x02\x00\x01")
    store.keep(1, ask(6, 0, 2), ask(6, 0, 2))
    assert not store._kept
    store.keep(1, ask(3, 0, 9), slave(3, 0, 9))
    for odd in (ask(3, 0, 0), ask(3, 0, 9) + b"\0", b"\x03", b"", ask(3, 0, 126)):
        assert store.answer(1, odd) is None, odd
    print(f"any part of a kept reply, {hits} random reads  OK")


def master():
    return gw._Master(types.SimpleNamespace(is_closing=lambda: False), "10.0.0.5:1")


def gateway(answer, ms=60000, timeout=0.15, **options):
    r, bus = g.memory_gateway(answer, timeout=timeout, baud=115200)
    r.mapping.options.modbus_cache_ms = ms
    for key, value in options.items():
        setattr(r.mapping.options, key, value)
    r = gw.ModbusGatewayRunner(r.mapping, logger=lambda _m: None)
    r._link.attach(bus.reader, bus)
    r._echo_known = bus.reader      # (no read that looks for an echo)
    return r, bus


def read(start, count=1):
    return modbus.read_pdu(3, start, count)


async def test_gateway():
    device = Device({i: 100 + i for i in range(20)})
    r, bus = gateway(device)
    a, b = master(), master()
    # ten equal requests of two masters, all waiting at once
    replies = await asyncio.gather(*(r._transaction(1, read(0, 10), master=m)
                                     for m in (a, b) for _ in range(5)))
    assert all(g.regs_of(x) == list(range(100, 110)) for x in replies)
    assert len(bus.requests) == 1 and r._bus_status()["from_memory"] == 9, bus.requests
    assert g.regs_of(await r._transaction(1, read(3, 2), master=a)) == [103, 104]
    assert len(bus.requests) == 1
    # not covered by one answer: it goes out
    await r._transaction(1, read(8, 4), master=a)
    assert len(bus.requests) == 2 and a.from_memory + b.from_memory == 10
    # a write drops the unit's, not another unit's
    await r._transaction(2, read(0), master=a)
    await r._transaction(1, modbus.write_single_register_pdu(0, 7), master=a)
    assert g.regs_of(await r._transaction(1, read(0), master=b)) == [7]
    sent = len(bus.requests)
    await r._transaction(2, read(0), master=b)
    assert len(bus.requests) == sent
    # ... also one that got no reply; a broadcast drops every unit's
    bus.answer = lambda u, p: [] if p[0] == 6 else device(u, p)
    await r._transaction(1, modbus.write_single_register_pdu(0, 8), master=a)
    await r._transaction(1, read(0), master=b)
    assert len(bus.requests) > sent + 1
    await r._transaction(0, modbus.write_single_register_pdu(0, 9), master=a)
    sent = len(bus.requests)
    await r._transaction(2, read(0), master=b)
    assert len(bus.requests) == sent + 1
    # a "read" with more behind it, which a slave may take for a write (to another unit, too)
    sent = len(bus.requests)
    await r._transaction(3, read(0) + b"\x02\x06\x00\x00\x00\x07", master=a)
    await r._transaction(2, read(0), master=b)
    assert len(bus.requests) == sent + 2, bus.requests[sent:]
    sent = len(bus.requests) - 1
    # our own reads (no master) always ask the slave
    await r._transaction(2, read(0))
    assert len(bus.requests) == sent + 2
    # a new port; a port that is gone
    new = g.MemoryBus(device)
    r._link.attach(new.reader, new)
    await r._transaction(2, read(0), master=b)
    assert len(new.requests) == 1
    r._link.down = True
    assert await r._transaction(2, read(0), master=b) == g.UNAVAILABLE_PDU
    body = await metrics_of_running(r)
    assert "ser2net_modbus_from_memory_total{" in body, body
    print("the gateway: shared answers, writes, broadcasts, a new port  OK")


async def metrics_of_running(r):
    r.status.bus = r._bus_status
    return await metrics_of(r)


async def test_age_and_errors():
    device = Device({0: 5})
    r, bus = gateway(device, ms=50)
    m = master()
    await r._transaction(1, read(0), master=m)
    device.regs[0] = 6
    await asyncio.sleep(0.12)
    assert g.regs_of(await r._transaction(1, read(0), master=m)) == [6]
    # it stops answering: nothing old, and the exception is not kept
    bus.answer = lambda u, p: []
    await asyncio.sleep(0.12)
    assert await r._transaction(1, read(0), master=m) == g.TIMEOUT_PDU
    r, bus = gateway(lambda u, p: [(0, modbus.rtu_wrap(u, b"\x83\x02"))])
    for _ in range(2):
        assert await r._transaction(1, read(0), master=m) == b"\x83\x02"
    assert len(bus.requests) == 2
    # off
    r, bus = gateway(device, ms=0)
    for _ in range(3):
        await r._transaction(1, read(0), master=m)
    assert len(bus.requests) == 3 and "from_memory" not in r._bus_status()
    print("age, exceptions and missing replies; off  OK")


async def test_poll_and_mqtt():
    points = [{"name": "sp", "unit": 1, "fn": 3, "address": 1, "writable": True},
              {"name": "x", "unit": 1, "fn": 3, "address": 2}]
    device = Device({1: 11, 2: 22})
    r, bus, c = edge(points, device)
    r._answers = modbus_cache.AnswerStore(60)
    r._echo_known = bus.reader
    c.connected()
    m = master()
    await r._poll_unit(r._units[1])
    sent = len(bus.requests)
    assert g.regs_of(await r._transaction(1, read(1), master=m)) == [11]    # (the poll's)
    assert len(bus.requests) == sent
    await r._poll_unit(r._units[1])     # (which asks the slave itself)
    assert len(bus.requests) == sent + 2
    assert await r.write_point(r.mapping.modbus_poll.points[0], 12) == 12
    assert g.regs_of(await r._transaction(1, read(1), master=m)) == [12]
    device.regs[1] = 13
    [(_p, value, _e)] = await r.read_now(r.mapping.modbus_poll.points[:1])
    assert value == 13, value
    await asyncio.wait_for(r.stop(), 20)
    print("the poll's answers serve masters; the poll, MQTT and the test read ask  OK")


async def test_two_masters_over_sockets():
    seen = []
    slave = await asyncio.start_server(g.echo_slave(seen), "127.0.0.1", 0)
    port = slave.sockets[0].getsockname()[1]
    async with g.running_gateway(port, None, {"modbus_cache_ms": 60000,
                                              "modbus_unit_map": {"255": 1}},
                                 read_only=True) as (runner, gwp):
        links = [await asyncio.open_connection("127.0.0.1", gwp) for _ in range(2)]
        for i in range(40):
            for n, (r, w) in enumerate(links):
                assert await g.request(r, w, i, (1, 255)[n]) == g.echo_answer(g.READ_PDU)
        assert len(seen) == 1, seen
        r, w = links[0]
        assert await g.request(r, w, 99, 1, bytes.fromhex("0600010002")) == b"\x86\x01"
        assert await g.request(r, w, 100, 1) == g.echo_answer(g.READ_PDU)
        assert len(seen) == 1 and runner.status.as_dict()["bus"]["from_memory"] == 80
        for _r, w in links:
            w.close()
    slave.close()
    print("two masters, a unit map, read-only: 81 reads, one on the line  OK")


def test_setting():
    def mapping(value):
        return MappingConfig.from_dict({
            "name": "mb", "serial": {"port": "/dev/ttyX"},
            "network": {"protocol": "modbus", "port": 1502, "bind_ip": "127.0.0.1"},
            "options": {"modbus_cache_ms": value}})
    for value, fine in ((0, True), (50, True), (60000, True), (49, False), (60001, False),
                        (-1, False)):
        m = mapping(value)
        m.validate()
        assert (gw.ModbusGatewayRunner(m)._answers is not None) == (fine and value > 0), value
        try:
            m.validate_input()
            assert fine, value
        except ConfigError as e:
            assert not fine and "50 to 60000" in str(e), (value, e)
    print("0 (off) or 50-60000 ms  OK")


async def main():
    test_store()
    await test_gateway()
    await test_age_and_errors()
    await test_poll_and_mqtt()
    await test_two_masters_over_sockets()
    test_setting()
    print("\nPASS: MODBUS CACHE")


if __name__ == "__main__":
    asyncio.run(main())
