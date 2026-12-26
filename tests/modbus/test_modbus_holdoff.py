"""options.modbus_holdoff_s: a unit that doesn't answer no longer holds up the others.

  * after three requests in a row without a reply (a master's, the poll's: whoever sent
    them) a master's request for that unit gets 0x0B at once, also one that waited for the
    bus meanwhile; a unit that answers is as quick as if the silent one were not there;
  * when the time is over the next request asks the unit: no reply begins the next pause, a
    reply (a slave's exception too) ends it; another port asks every unit again;
  * never held off: writes that MQTT asks for (safe values, a pulse's off-write), broadcasts;
  * the status, the dashboard row, /metrics and the log name the unit once it has answered at
    least once: a scan of all ids lists none that is not there;
  * off (the default): every request goes out, the status is as before.

Run: python3 tests/modbus/test_modbus_holdoff.py
"""
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tests.modbus import test_modbus_gateway as g
from tests._modbus_edge import Device, edge
from tests.modbus.test_modbus_unit_health import metrics_of
from ser2netweb.config import ConfigError, MappingConfig, modbus_holdoff
from ser2netweb.engine import modbus
from ser2netweb.engine import modbus_gateway as gw
from ser2netweb.web.routes.mappings import _shown_status

READ = modbus.read_pdu(3, 0, 1)
DEAD = g.TIMEOUT_PDU


def master():
    return gw._Master(types.SimpleNamespace(is_closing=lambda: False), "10.0.0.5:1")


def gateway(answer, holdoff, logs=None, timeout=0.1):
    logs = [] if logs is None else logs
    r, bus = g.memory_gateway(answer, timeout=timeout, baud=115200)
    r.mapping.options.modbus_holdoff_s = holdoff
    r = gw.ModbusGatewayRunner(r.mapping, logger=logs.append)
    r._link.attach(bus.reader, bus)
    return r, bus


def alive(*units):
    """The units that answer (a live set)."""
    there, device = set(units), Device({0: 7})
    return there, lambda u, p: device(u, p) if u in there else []


async def ask(r, unit, m):
    loop = asyncio.get_running_loop()
    start = loop.time()
    return await r._transaction(unit, READ, master=m), loop.time() - start


async def test_holdoff():
    there, answer = alive(1, 5)
    logs = []
    r, bus = gateway(answer, 30, logs, timeout=0.4)
    a, b = master(), master()
    assert g.regs_of((await ask(r, 5, a))[0]) == [7]
    assert [u["unit"] for u in r.status.units] == [5] and not r.status.units[0]["polled"]
    there.discard(5)
    for _ in range(3):
        assert (await ask(r, 5, a))[0] == DEAD
    sent = len(bus.requests)
    replies = await asyncio.gather(*(ask(r, 5, m) for m in (a, b) for _ in range(5)))
    assert all(reply == DEAD for reply, _t in replies) and len(bus.requests) == sent
    assert all(t >= gw.HELD_ANSWER_S * 0.5 for _r, t in replies), replies   # (paced)
    # two masters, one of them keeps asking the silent unit: the other is not held up
    async def hammer():
        for _ in range(10):
            await ask(r, 5, a)
    busy = asyncio.create_task(hammer())
    worst = max([(await ask(r, 1, b))[1] for _ in range(10)])
    await busy
    assert worst < 0.3, worst      # (less than one response timeout)
    row = {u["unit"]: u for u in r.status.as_dict()["units"]}[5]
    assert row["state"] == "held-off" and row["held_requests"] == 20, row
    assert 25 <= row["held_until"] - time.time() <= 31, row
    assert _shown_status(r.status.as_dict(), "units") == ((5, False),)
    assert sum("no reply to 3 requests in a row" in m for m in logs) == 1, logs
    print(f"held off after 3 misses; the live unit answers within {worst * 1000:.0f} ms  OK")

    # its time is over: one request asks it, the others that wait for the bus are not sent
    r._silences[5].until = time.monotonic() - 1
    sent = len(bus.requests)
    assert all(x[0] == DEAD for x in await asyncio.gather(*(ask(r, 5, a) for _ in range(4))))
    assert len(bus.requests) == sent + 1 and r._hold_left(5) > 25, bus.requests[sent:]
    # it answers, with an exception: the unit is there
    r._silences[5].until = time.monotonic() - 1
    bus.answer = lambda u, p: [(0, modbus.rtu_wrap(u, bytes([p[0] | 0x80, 2])))]
    assert (await ask(r, 5, a))[0] == b"\x83\x02"
    assert r._hold_left(5) == 0 and any("unit 5 answers again" in m for m in logs), logs
    assert {u["unit"]: u["state"] for u in r.status.units}[5] == "online", r.status.units
    print("the next request asks it again: no reply pauses it anew, an exception ends it  OK")


async def test_queued_and_late():
    """Requests queued for the unit while it goes silent; a reply that comes late."""
    _there, answer = alive(1)
    r, bus = gateway(answer, 30)
    m = master()
    replies = await asyncio.gather(*(ask(r, 5, m) for _ in range(12)))
    assert all(reply == DEAD for reply, _t in replies)
    assert len(bus.requests) == 3, bus.requests
    # late replies are not a reply to the next unit's request
    r, bus = gateway(lambda u, p: [(0.15 if u == 5 else 0, g.regs_reply(u, 1, base=u))], 30)
    for _ in range(3):
        assert (await ask(r, 5, m))[0] == DEAD
        assert g.regs_of((await ask(r, 1, m))[0]) == [1]
    assert r._hold_left(5) > 0
    print("requests queued for a unit that goes silent cost no bus time  OK")


async def test_scan_and_port():
    _there, answer = alive(1)
    r, bus = gateway(answer, 30, timeout=0.01)
    m = master()
    for unit in range(1, 41):
        await ask(r, unit, m)
    assert [u["unit"] for u in r.status.units] == [1], r.status.units
    for _ in range(3):
        await ask(r, 9, m)
    assert r._hold_left(9) > 0
    new = g.MemoryBus(answer)       # the port was opened again
    r._link.attach(new.reader, new)
    assert r._hold_left(9) == 0
    await ask(r, 9, m)
    assert len(new.requests) == 1
    print("a scan lists only the units that are there; a new port asks each again  OK")


async def test_never_held():
    points = [{"name": "lamp", "unit": 5, "fn": 1, "address": 0, "dtype": "bool",
               "writable": True, "pulse_ms": 50},
              {"name": "sp", "unit": 5, "fn": 3, "address": 1, "writable": True,
               "safe_value": 3, "safe_after_s": 1}]
    there, answer = alive(5)
    r, bus, c = edge(points, answer, timeout=0.1)
    r._holdoff = 60
    c.connected()
    await r._poll_unit(r._units[5])
    there.discard(5)
    for _ in range(4):              # (the poll's misses count too)
        await r._poll_unit(r._units[5])
    assert r._hold_left(5) > 0
    r._report_units()
    row = r.status.units[0]
    assert (row["state"], len(r.status.units)) == ("offline", 1) and row["held_until"], row
    there.add(5)
    sent = len(bus.requests)
    await r.write_point(r.mapping.modbus_poll.points[1], 9)     # a write from MQTT
    assert len(bus.requests) > sent and r._hold_left(5) == 0    # (it answered: over)
    r._silences[5].until = time.monotonic() + 60
    sent = len(bus.requests)
    assert await r._transaction(0, modbus.write_single_register_pdu(1, 4),
                                master=master())        # a broadcast
    assert len(bus.requests) == sent + 1
    await asyncio.wait_for(r.stop(), 20)
    print("writes from MQTT, a poll and broadcasts always go out  OK")


async def test_metrics_and_off():
    there, answer = alive(5)
    r, _bus = gateway(answer, 30)
    m = master()
    await ask(r, 5, m)
    there.clear()
    for _ in range(4):
        await ask(r, 5, m)
    body = await metrics_of(r)
    assert 'unit_held_off{' in body and 'unit="5"} 1' in body, body
    assert "ser2net_modbus_unit_held_requests_total" in body
    assert "ser2net_modbus_unit_up{" not in body and "poll_errors_total{" not in body, body
    # off: as before
    r, bus = gateway(lambda u, p: [], 0, timeout=0.02)
    for _ in range(6):
        assert (await ask(r, 5, m))[0] == DEAD
    assert len(bus.requests) == 6 and r.status.units == [] and not r._silences
    print("metrics; off: every request goes out  OK")


def test_setting():
    def mapping(value):
        return MappingConfig.from_dict({
            "name": "mb", "serial": {"port": "/dev/ttyX"},
            "network": {"protocol": "modbus", "port": 1502, "bind_ip": "127.0.0.1"},
            "options": {"modbus_holdoff_s": value}})
    assert modbus_holdoff(MappingConfig().options) == 0
    for value, used, fine in ((0, 0, True), (1, 1, True), (600, 600, True), (601, 0, False),
                              (-1, 0, False)):
        m = mapping(value)
        m.validate()
        assert modbus_holdoff(m.options) == used, value
        try:
            m.validate_input()
            assert fine, value
        except ConfigError as e:
            assert not fine and "0 (off) or 1 to 600" in str(e), (value, e)
    print("0 (off) or 1-600 s; a stored value outside reads as off  OK")


async def main():
    await test_holdoff()
    await test_queued_and_late()
    await test_scan_and_port()
    await test_never_held()
    await test_metrics_and_off()
    test_setting()
    print("\nPASS: MODBUS HOLD-OFF")


if __name__ == "__main__":
    asyncio.run(main())
