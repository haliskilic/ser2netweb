"""What the Modbus gateway's edge mode tells the broker, the log and the page.

On an in-memory bus with a stand-in for the MQTT client (tests/_modbus_edge.py). Checks:
  * JSON values at QoS 0: a "bad" that was published while the broker was away is published
    again after the reconnect; at QoS 1 it comes once;
  * a DCMD with more metrics than the write queue takes, or that waits too long: each point
    that was not written is reported in a DDATA, and one log line names them all;
  * a safe value whose turn on the bus comes after the broker is back is not written; it is
    if the broker goes away again within the same outage;
  * a JSON /set with a number of thousands of digits gets a short answer; writes that never
    reach the bus are logged at most once a minute per point;
  * how long a unit was offline does not depend on the wall clock;
  * the test read's reasons are worded by the page, in the user's language;
  * a Sparkplug node's first bdSeq is stored off the event loop.

Run: python3 tests/modbus/test_modbus_edge_state.py
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT
from tests._modbus_edge import Device, edge, until

from ser2netweb.config import ModbusPoint
from ser2netweb.engine import modbus, sparkplug, sparkplug_node
from ser2netweb.engine import modbus_gateway as gw

SP = {"name": "sp", "unit": 1, "fn": 3, "address": 10, "dtype": "uint16", "writable": True}


async def test_bad_after_outage():
    for qos in (0, 1):
        device, dead = Device({10: 215}), [False]
        r, _bus, c = edge([SP], lambda u, p, d=device, x=dead: [] if x[0] else d(u, p),
                          timeout=0.02, mqtt={"value_format": "json", "retain": True, "qos": qos})
        c.connected()
        await r._poll_unit(r._units[1])
        assert json.loads(c.retained["plant/a/sp"])["value"] == 215
        c.lost()
        dead[0] = True
        for _ in range(3):
            await r._poll_unit(r._units[1])
        assert r._units[1].state == "offline"
        c.got.clear()
        c.connected()
        last = json.loads(c.retained["plant/a/sp"])
        assert (last["value"], last["quality"]) == (None, "bad"), (qos, last)
        assert len(c.payloads("plant/a/sp")) == 1, c.got
        c.connected()
        dead[0] = False
        await r._poll_unit(r._units[1])
        c.got.clear()
        c.connected()
        assert not c.payloads("plant/a/sp"), "a point that reads again is not bad"
    print("JSON values: a unit lost during an outage is 'bad' after the reconnect  OK")


def dcmd(values):
    return sparkplug.encode_payload(sparkplug.Payload(1, [
        sparkplug.Metric(name, sparkplug.DataType.UInt16, v) for name, v in values.items()], None))


async def test_big_dcmd():
    for why, n in (("busy", 40), ("expired", 10)):
        device, logs = Device(), []
        points = [dict(SP, name=f"sp{i}", address=100 + i) for i in range(n)]
        r, _bus, c = edge(points, device, "sparkplug_b", logs=logs)
        c.connected()
        await r._poll_unit(r._units[1])
        c.got.clear()
        logs.clear()
        with mock.patch.object(gw, "WRITE_EXPIRE_S", -1.0 if why == "expired" else 10.0):
            c.deliver("spBv1.0/ser2net/DCMD/edge/unit1",
                      dcmd({f"sp{i}": 1000 + i for i in range(n)}))
            assert await until(lambda r=r: r._writer.done() and not getattr(r, "_refused_soon", None))
        told = {}
        for topic, payload in c.got:
            if "/DDATA/" in topic:
                told.update({m.name: m.value for m in sparkplug.decode_payload(payload).metrics})
        written = 32 if why == "busy" else 0
        assert told == {f"sp{i}": 1000 + i if i < written else 0 for i in range(n)}, told
        lines = [m for m in logs if f"({why})" in m]
        assert len(lines) == 1, logs
        assert all(f"'sp{i}'" in lines[0] for i in range(written, n)), lines
    print("a DCMD that does not fit: the points not written are in a DDATA and in the log  OK")


async def test_safe_value_in_time():
    device, logs = Device({10: 55}), []
    r, _bus, c = edge([dict(SP, safe_value=0, safe_after_s=1)], device, logs=logs)
    c.connected()
    await r._bus_lock.acquire()  # (another master's request takes its time)
    c.lost()
    assert await until(lambda: r._writer is not None, 5), logs
    await asyncio.sleep(0.05)
    c.connected()
    r._bus_lock.release()
    assert await until(r._writer.done)
    assert device.regs[10] == 55, "written although the broker is back"
    row = r.status.safe["points"][0]
    assert (row["written"], row["error"]) == (None, ""), row
    c.lost()  # (the same outage: the broker was not back for long enough)
    assert await until(lambda: device.regs[10] == 0, 5), logs
    assert await until(lambda: r.status.safe["state"] == "applied"), r.status.safe
    r._safe_task.cancel()
    print("a safe value whose turn comes when the broker is back is not written  OK")


async def test_refused_writes():
    logs = []
    r, bus, c = edge([dict(SP, max=10)], Device(), logs=logs)
    c.connected()
    c.deliver("plant/a/sp/set", b'{"value": ' + b"9" * 4200 + b', "id": 1}')
    assert await until(lambda: c.payloads("plant/a/sp/set/result"))
    answer = c.payloads("plant/a/sp/set/result")[0]
    assert len(answer) < 150 and json.loads(answer)["id"] == 1, len(answer)
    for i in range(200):
        c.deliver("plant/a/sp/set", b"99")
        assert await until(lambda n=i: len(c.payloads("plant/a/sp/set/result")) == n + 2)
    lines = [m for m in logs if "sp" in m and "maximum" in m]
    assert len(lines) == 1 and max(map(len, logs)) < 300, (len(lines), logs[:3])
    assert not bus.requests
    try:
        modbus.encode_value(1e308, "uint16")
    except ValueError as e:
        assert len(str(e)) < 150, len(str(e))
    else:
        raise AssertionError("modbus.encode_value: not refused")
    print("a refused number is quoted short, and not logged for each message  OK")


async def test_offline_duration():
    device, dead, logs = Device(), [True], []
    r, _bus, _c = edge([SP], lambda u, p: [] if dead[0] else device(u, p), logs=logs,
                       timeout=0.02)
    for _ in range(3):
        await r._poll_unit(r._units[1])
    dead[0] = False
    real = gw.time.time
    with mock.patch.object(gw.time, "time", lambda: real() + 4 * 86400):  # NTP sets the clock
        await r._poll_unit(r._units[1])
    line = next(m for m in logs if "answers again" in m)
    assert "h" not in line.split("offline for")[1], line
    print("the time a unit was offline is not the wall clock's  OK")


async def test_read_now_reasons():
    from jinja2 import Environment, FileSystemLoader
    with open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8") as fh:
        texts = json.load(fh)
    points = [ModbusPoint.from_dict(dict(SP, unit=u, name=f"u{u}")) for u in (0, 1, 2, 9)]

    def answer(unit, pdu):
        return [] if unit == 9 else [(0, modbus.rtu_wrap(unit, bytes([0x83, unit])))]
    r, _bus, _c = edge([SP], answer, timeout=0.05)
    rows = await r.read_now(points)
    r._link.down = True
    rows += await r.read_now(points[1:2])
    assert [e for _p, _v, e in rows] == [
        "not read: unit 0 (broadcast) or write-only", "modbus exception 0x01",
        "modbus exception 0x02", "no reply from unit 9 within 0.05 s",
        "the serial port is down"], rows
    env = Environment(loader=FileSystemLoader(os.path.join(ROOT, "ser2netweb", "web", "templates")),
                      autoescape=True)
    env.filters["softbreak"] = str
    page = env.get_template("_modbus_read.html").render(
        _=lambda text, **kw: texts[text] % kw, error=None, more=False,
        rows=[{"name": p.name, "unit": p.unit, "value": v, "error": e} for p, v, e in rows])
    for text in ("Okunmadı: unit 0", "0x01: cihaz bu işlevi", "0x02: cihazda böyle",
                 "Unit 9 0.05 sn içinde yanıt vermedi", "Seri port kapalı"):
        assert text in page, (text, page)
    assert "modbus exception" not in page and "not read" not in page, page
    print("the test read's reasons are worded in the user's language  OK")


async def test_bdseq_off_the_loop():
    seen = []
    real = sparkplug_node.save_bdseq

    def save(*a, **k):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(*a, **k)
    r, _bus, _c = edge([SP], Device(), "sparkplug_b")
    r.mapping.network.port, r.mapping.mqtt.host = 0, "127.0.0.1"
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(sparkplug_node, "save_bdseq", save):
        runner = gw.ModbusGatewayRunner(r.mapping, logger=lambda _m: None, state_dir=d)
        await runner.start()
        await asyncio.wait_for(runner.stop(), 10)
        assert os.path.isfile(os.path.join(d, sparkplug_node.BDSEQ_FILE))
    assert seen and not any(seen), f"stored on the event loop: {seen}"
    print("the first bdSeq of a run is stored off the event loop  OK")


async def main():
    await test_bad_after_outage()
    await test_big_dcmd()
    await test_safe_value_in_time()
    await test_refused_writes()
    await test_offline_duration()
    await test_read_now_reasons()
    await test_bdseq_off_the_loop()
    print("\nPASS: Modbus edge mode state")


if __name__ == "__main__":
    asyncio.run(main())
