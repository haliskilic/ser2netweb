"""What became of the requests on a Modbus gateway's line, per unit (engine/modbus_stats.py).

  * each outcome counts once: a good reply, an exception by its code, no reply, a damaged one
    (cut short, a wrong CRC, another answer), a late one; an adapter's echo is none of them;
    a read made twice counts once; a broadcast counts for no unit;
  * response times: last, mean, buckets; how busy the line was;
  * units that never answered share one row, after the unit map; a scan adds no series;
  * /metrics: a proper histogram (one # TYPE line, buckets that add up), requests by result;
  * the Modbus tab: the worst unit first, 204 while nothing changed, counting afresh for
    operators, a stopped gateway, no tab for other mappings.

Run: python3 tests/modbus/test_modbus_stats.py
"""
import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tests._server import Browser, Server, free_port
from tests.modbus import test_modbus_gateway as g
from tests.modbus.test_modbus_unit_health import metrics_of
from ser2netweb.engine import modbus
from ser2netweb.engine.modbus_stats import BUCKETS, BusStats, worst_first
from ser2netweb.web.auth import hash_password

READ = modbus.read_pdu(3, 0, 1)


def rows(r):
    return {u["unit"]: u for u in r._bus_status()["units"]}


async def test_outcomes():
    good = g.regs_reply(1, 1)
    answers = [[(0.02, good)], [(0, modbus.rtu_wrap(1, b"\x83\x02"))], [],
               [(0, good[:4])], [(0, good[:-1] + b"\x00")], [(0, modbus.rtu_wrap(1, READ))],
               [(0, modbus.rtu_wrap(1, READ)), (0.01, good)]]
    want = ["ok", "exception", "no_reply", "damaged", "damaged", "no_reply", "ok"]
    for answer, outcome in zip(answers, want):
        r, _bus = g.memory_gateway(lambda u, p, a=answer: a, timeout=0.1, baud=115200)
        r._stats.count(1, b"\x03\x02\x00\x00", 0.001)      # (it has answered before)
        await r._transaction(1, READ)
        row = rows(r)[1]
        got = {"ok": row["ok"] - 1, "exception": sum(row["exceptions"].values()),
               "no_reply": row["no_reply"], "damaged": row["damaged"]}
        assert got == {**dict.fromkeys(got, 0), outcome: 1}, (answer, outcome, row)
        assert row["requests"] == 2 == row["ok"] + sum(row["exceptions"].values()) \
            + row["no_reply"] + row["damaged"], row
    print("each outcome counts once, an echo is none  OK")


async def test_late_twice_and_broadcast():
    slow = [True]

    def answer(u, p):
        return [(0.15 if slow[0] else 0, g.regs_reply(u, 1, base=7))]
    r, bus = g.memory_gateway(answer, timeout=0.1, baud=115200)
    r._stats.count(1, b"\x03\x02\x00\x00", 0.001)
    assert await r._transaction(1, READ) == g.TIMEOUT_PDU
    slow[0] = False
    assert g.regs_of(await r._transaction(1, READ)) == [7]
    row = rows(r)[1]
    assert (row["no_reply"], row["late"], row["ok"]) == (1, 1, 2), row
    # an unanswered read, then one that is made twice to be sure: one request
    bus.answer = lambda u, p: []
    await r._transaction(1, READ)
    bus.answer = answer
    sent, before = len(bus.requests), rows(r)[1]["requests"]
    await r._transaction(1, READ)
    assert len(bus.requests) == sent + 2 and rows(r)[1]["requests"] == before + 1
    await r._transaction(0, modbus.write_single_register_pdu(0, 1))
    assert set(rows(r)) == {1}, rows(r)
    status = r._bus_status()
    assert status["busy_s"] > 0.3 and 0 < status["busy_percent"] <= 100, status
    print("late replies, reads made twice, broadcasts, the line's use  OK")


async def test_silent_units_and_metrics():
    r, _bus = g.memory_gateway(lambda u, p: [(0.02, g.regs_reply(u, 1))] if u == 5 else [],
                               timeout=0.01, baud=115200)
    r._resp_timeout = 0.2
    for _ in range(3):
        await r._transaction(5, READ)
    r._resp_timeout = 0.005
    for unit in range(10, 40):
        await r._transaction(unit, READ)
    table = r._bus_status()["units"]
    assert [u["unit"] for u in table] == [5, None] and table[1]["no_reply"] == 30, table
    assert [u["unit"] for u in worst_first(table)] == [None, 5]
    r.status.bus = r._bus_status
    body = await metrics_of(r)
    assert body.count("# TYPE ser2net_modbus_response_seconds histogram") == 1, body
    block = body.split("# TYPE ser2net_modbus_response_seconds histogram\n")[1].split("#")[0]
    lines = block.strip().splitlines()
    assert len(lines) == len(BUCKETS) + 3 and all('unit="5"' in ln for ln in lines), lines
    counts = [int(ln.rsplit(" ", 1)[1]) for ln in lines[:len(BUCKETS) + 1]]
    assert counts == sorted(counts) and counts[-1] == 3 and 'le="+Inf"' in lines[len(BUCKETS)]
    assert re.search(r'requests_total\{[^}]*unit="never-answered",result="no-reply"\} 30', body)
    assert re.search(r'requests_total\{[^}]*unit="5",result="ok"\} 3', body), body
    assert "ser2net_modbus_bus_busy_seconds_total{" in body
    print("units that never answered share one row; /metrics histogram  OK")


def test_numbers():
    s = BusStats()
    for took in (0.005, 0.02, 0.02, 0.7, 30.0):
        s.count(1, b"\x03\x02\x00\x00", took)
    row = s.as_list()[0]
    assert row["times"]["buckets"] == [1, 3, 3, 3, 3, 3, 4, 4] and row["times"]["count"] == 5
    assert row["last_ms"] == 30000 and row["mean_ms"] == 6149, row
    s.reset()
    assert s.as_list() == []
    print("buckets, mean, last; counting afresh  OK")


def test_tab():
    gw_port = free_port()
    mapping = {"id": "stats0000001", "name": "gw", "enabled": True,
               "serial": {"port": "/dev/ttyNOSUCH0"},
               "network": {"mode": "server", "protocol": "modbus", "bind_ip": "127.0.0.1",
                           "port": gw_port}}
    raw = {"id": "stats0000002", "name": "raw", "enabled": False,
           "serial": {"port": "/dev/ttyNOSUCH1"}, "network": {"port": free_port()}}
    users = [{"username": "admin", "password_hash": hash_password("adminpass"),
              "role": "admin"}]
    with Server({"users": users, "mappings": [mapping, raw]}) as srv:
        b = Browser(srv.base)
        b.login("admin", "adminpass")
        st, _, panel = b.get("/api/mappings/stats0000001/history")
        assert st == 200 and 'data-mh-tab="modbus"' in panel, panel[:600]
        st, _, panel = b.get("/api/mappings/stats0000002/history")
        assert st == 200 and 'data-mh-tab="modbus"' not in panel
        st, _, tab = b.get("/api/mappings/stats0000001/modbus-stats")
        assert st == 200 and "data-modbus-stats" in tab and "modbus-stats-reset" in tab, tab
        st, _, tab = b.get("/api/mappings/stats0000002/modbus-stats")
        assert st == 200 and "not running" in tab, tab
        st, _, tab = b.post("/api/mappings/stats0000001/modbus-stats/reset", {}, htmx=True)
        assert st == 200 and "No request has been on the line yet" in tab, (st, tab)
        st, _, tab = b.get("/api/mappings/nosuch/modbus-stats")
        assert st == 286 and "deleted" in tab, (st, tab)
    print("the Modbus tab: gateways only, counting afresh  OK")


async def main():
    await test_outcomes()
    await test_late_twice_and_broadcast()
    await test_silent_units_and_metrics()
    test_numbers()


if __name__ == "__main__":
    asyncio.run(main())
    test_tab()
    print("\nPASS: MODBUS STATISTICS")
