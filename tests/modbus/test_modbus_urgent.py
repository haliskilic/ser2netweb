"""options.modbus_urgent: urgent requests go ahead of the others that wait for the line.

  * BusTurns: first come, first served within each queue, at most four urgent turns in a row
    while others wait; a cancelled waiter, also one just handed its turn, and an error in a
    turn never leave the line taken;
  * the gateway: writes (a master's, MQTT's), the requests of high-priority masters, both, or
    none (the default: the order they came in); one master's requests keep their order;
  * the status says how long requests waited for the line;
  * the setting's check, and a warning when no master can be a high-priority one.

Run: python3 tests/modbus/test_modbus_urgent.py
"""
import asyncio
import os
import random
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tests._modbus_edge import Device, edge
from tests.modbus import test_modbus_gateway as g
from ser2netweb.config import ConfigError, MappingConfig
from ser2netweb.engine import modbus
from ser2netweb.engine import modbus_gateway as gw
from ser2netweb.engine.busturns import URGENT_IN_A_ROW, BusTurns


async def test_turns():
    turns, order = BusTurns(), []

    async def one(name, urgent=False):
        async with turns.turn(urgent):
            order.append(name)
            await asyncio.sleep(0)
    await turns.acquire()
    tasks = [asyncio.create_task(one(f"n{i}")) for i in range(3)]
    await asyncio.sleep(0)
    tasks += [asyncio.create_task(one(f"u{i}", True)) for i in range(6)]
    await asyncio.sleep(0)
    turns.release()
    await asyncio.gather(*tasks)
    assert URGENT_IN_A_ROW == 4
    assert order == ["u0", "u1", "u2", "u3", "n0", "u4", "u5", "n1", "n2"], order
    assert not turns.locked() and turns.waits() is not None
    print("urgent first, four in a row at most while others wait  OK")


async def test_turns_cancelled():
    turns = BusTurns()

    async def one(urgent=False, fail=False):
        async with turns.turn(urgent):
            await asyncio.sleep(0)
            if fail:
                raise ValueError
    # cancelled just after it was handed the turn, before it could run
    await turns.acquire()
    first, second = asyncio.create_task(one()), asyncio.create_task(one())
    await asyncio.sleep(0)
    turns.release()
    first.cancel()
    await asyncio.wait_for(second, 2)
    assert not turns.locked()
    rng = random.Random(137)
    for _ in range(200):
        tasks = [asyncio.create_task(one(rng.random() < 0.5, rng.random() < 0.3))
                 for _ in range(12)]
        for t in rng.sample(tasks, 5):
            await asyncio.sleep(0)
            t.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
        assert not turns.locked() and not turns._urgent and not turns._others
    print("cancelled waiters and errors: the line is free again  OK")


def gateway(answer, urgent, timeout=0.3):
    r, bus = g.memory_gateway(answer, timeout=timeout, baud=115200)
    r.mapping.options.modbus_urgent = urgent
    r = gw.ModbusGatewayRunner(r.mapping, logger=lambda _m: None)
    r._link.attach(bus.reader, bus)
    r._echo_known = bus.reader      # (no read that looks for an echo)
    return r, bus


def master(priority=False):
    return gw._Master(types.SimpleNamespace(is_closing=lambda: False), "10.0.0.5:1",
                      priority=priority)


async def test_gateway_order():
    write = modbus.write_single_register_pdu(9, 1)
    want = {"": [0, 1, 2, "w", 3], "writes": [0, "w", 1, 2, 3],
            "priority-masters": [0, 3, 1, 2, "w"], "both": [0, "w", 3, 1, 2]}
    for urgent, order in want.items():
        device = Device()
        r, bus = gateway(lambda u, p, d=device: [(0.01, d.reply(u, p))], urgent)
        plain, high = master(), master(priority=True)
        await asyncio.gather(
            *(r._transaction(1, modbus.read_pdu(3, a, 1), master=plain) for a in (0, 1, 2)),
            r._transaction(1, write, master=plain),
            r._transaction(1, modbus.read_pdu(3, 3, 1), master=high))
        got = ["w" if p == write else p[2] for _u, p in bus.requests]
        assert got == order, (urgent, got)
        status = r._bus_status()
        assert status["wait_max_ms"] >= status["wait_ms"] >= 0, status
    # an MQTT write
    points = [{"name": "sp", "unit": 1, "fn": 3, "address": 9, "writable": True, "poll": False}]
    device = Device()
    r, bus, _c = edge(points, lambda u, p: [(0.01, device.reply(u, p))])
    r._urgent, r._echo_known = "writes", bus.reader
    reads = [asyncio.create_task(r._transaction(1, modbus.read_pdu(3, a, 1), master=master()))
             for a in range(5)]
    await asyncio.sleep(0)
    await r.write_point(r.mapping.modbus_poll.points[0], 1)
    await asyncio.gather(*reads)
    assert [p[0] for _u, p in bus.requests][:2] == [3, 6], bus.requests
    await asyncio.wait_for(r.stop(), 20)
    print("the gateway: writes, high-priority masters, both, or the order they came  OK")


def test_setting():
    def mapping(value, **network):
        return MappingConfig.from_dict({
            "name": "mb", "serial": {"port": "/dev/ttyX"},
            "network": dict({"protocol": "modbus", "port": 1502, "bind_ip": "127.0.0.1"},
                            **network), "options": {"modbus_urgent": value}})
    for value in ("", "writes", "priority-masters", "both"):
        mapping(value).validate_input()
    bad = mapping("reads")
    bad.validate()
    assert gw.ModbusGatewayRunner(bad)._urgent == ""
    try:
        bad.validate_input()
        raise AssertionError("modbus_urgent 'reads' accepted")
    except ConfigError as e:
        assert "'priority-masters'" in str(e), e
    assert any("no master is one" in n for n in mapping("both").ignored_settings())
    assert not mapping("both", priority_client_ips=["10.0.0.7"]).ignored_settings()
    assert not mapping("writes").ignored_settings()
    print("the setting and its warning  OK")


async def main():
    await test_turns()
    await test_turns_cancelled()
    await test_gateway_order()
    test_setting()
    print("\nPASS: MODBUS URGENT REQUESTS")


if __name__ == "__main__":
    asyncio.run(main())
