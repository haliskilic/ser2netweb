"""The Modbus gateway's traffic history (issue #191): who each request on the RTU bus is for.

Checked, with a stand-in RTU slave behind the gateway (tests/_device.py's device, answering
FC3 and FC6) and a history store of its own:
  * each Modbus/TCP master is a session (modbus-tcp, its peer); a request it sends is
    TO_DEVICE in its name and the slave's reply FROM_DEVICE to that same session, both with
    the unit id the master sent and its transaction id (META); two masters are told apart;
    the unit map's RTU unit is in the frame, the master's in the META; the close counts the
    bytes of the requests and replies;
  * a write from MQTT is recorded in the name of an mqtt session (with the point), its
    read-back too; a Sparkplug DCMD in the name of a sparkplug session;
  * the mapping form's test read is recorded in the name of the session it is given;
  * the poll (edge mode) is ser2netweb's own: session 0, no META.

Run: python3 tests/history/test_history_modbus.py
"""
import asyncio
import contextlib
import os
import struct
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._device import FakeDevice, _fast_pause, until
from tests._server import free_port
from tests.history.test_history_capture import Hist, of

from ser2netweb.config import MappingConfig, ModbusPoint
from ser2netweb.engine import modbus, serial_io, serial_link
from ser2netweb.engine.modbus_gateway import ModbusGatewayRunner
from ser2netweb.history import records as R
from ser2netweb.history.capture import Session


class Slave(FakeDevice):
    """An RTU slave (units 1 and 2): FC3 answers register n with 100 * unit + n, FC6 echoes
    the write."""

    async def _serve(self, reader, writer):
        self._ends.append(writer)
        buf = bytearray()
        with contextlib.suppress(ConnectionError, OSError):
            while data := await reader.read(4096):
                self.heard += data
                buf += data
                while len(buf) >= 8:
                    frame, buf = bytes(buf[:8]), buf[8:]
                    unit, pdu = modbus.rtu_unwrap(frame)
                    if unit not in (1, 2):
                        continue
                    if pdu[0] == 3:
                        start, count = struct.unpack(">HH", pdu[1:5])
                        regs = b"".join(struct.pack(">H", 100 * unit + start + i)
                                        for i in range(count))
                        reply = bytes([3, len(regs)]) + regs
                    else:
                        reply = pdu
                    writer.write(modbus.rtu_wrap(unit, reply))
                    await writer.drain()
        with contextlib.suppress(ValueError):
            self._ends.remove(writer)
        writer.close()


def gateway(port: int, **extra) -> MappingConfig:
    return MappingConfig.from_dict({
        "name": "gw", "enabled": True, "serial": {"port": "/dev/s2n-hist-mb", "baudrate": 115200},
        "network": {"protocol": "modbus", "bind_ip": "127.0.0.1", "port": port,
                    "max_connections": 4},
        "options": {"modbus_unit_map": {"5": 1}, "modbus_response_timeout_s": 0.5},
        **extra})


async def ask(reader, writer, txn: int, unit: int, pdu: bytes) -> bytes:
    writer.write(modbus.build_tcp_adu(txn, unit, pdu))
    await writer.drain()
    head = await asyncio.wait_for(reader.readexactly(7), 5)
    _txn, _proto, length, _unit = struct.unpack(">HHHB", head)
    return await asyncio.wait_for(reader.readexactly(length - 1), 5)


@contextlib.asynccontextmanager
async def running(m, device, hist):
    runner = ModbusGatewayRunner(m, logger=lambda _msg: None, history=hist.line)
    with mock.patch.object(serial_io, "open_serial", device.open), \
            mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
        await runner.start()
        try:
            await until(lambda: runner._link.is_open and device.is_open)
            yield runner
        finally:
            await asyncio.wait_for(runner.stop(), 15)


async def t_masters() -> None:
    hist, device = Hist(), await Slave().start()
    try:
        async with running(gateway(free_port()), device, hist) as runner:
            port = runner._server.sockets[0].getsockname()[1]
            r1, w1 = await asyncio.open_connection("127.0.0.1", port)
            r2, w2 = await asyncio.open_connection("127.0.0.1", port)
            await until(lambda: runner.status.client_count == 2)
            read = modbus.read_pdu(3, 10, 1)
            assert await ask(r1, w1, 0x1111, 1, read) == b"\x03\x02\x00\x6e"   # 110
            assert await ask(r2, w2, 0x2222, 2, read) == b"\x03\x02\x00\xd2"   # 210
            assert await ask(r1, w1, 0x1112, 5, read) == b"\x03\x02\x00\x6e"   # unit map 5->1
            w1.close()
            w2.close()
            await until(lambda: runner.status.client_count == 0)
        evs = hist.events()
        masters = of(evs, R.SESSION_OPEN, kind="modbus-tcp")
        assert len(masters) == 2, masters
        s1, s2 = masters[0].sid, masters[1].sid
        assert masters[0].attrs["peer"].startswith("127.0.0.1:"), masters
        data = [(e.direction, e.sid, e.meta, e.data) for e in evs if e.is_data]
        want = [
            ("to", s1, {"unit": 1, "tid": 0x1111}, modbus.rtu_wrap(1, read)),
            ("from", s1, {"unit": 1, "tid": 0x1111}, modbus.rtu_wrap(1, b"\x03\x02\x00\x6e")),
            ("to", s2, {"unit": 2, "tid": 0x2222}, modbus.rtu_wrap(2, read)),
            ("from", s2, {"unit": 2, "tid": 0x2222}, modbus.rtu_wrap(2, b"\x03\x02\x00\xd2")),
            ("to", s1, {"unit": 5, "tid": 0x1112}, modbus.rtu_wrap(1, read)),
            ("from", s1, {"unit": 5, "tid": 0x1112}, modbus.rtu_wrap(1, b"\x03\x02\x00\x6e")),
        ]
        assert data == want, data
        closes = {e.sid: e.attrs for e in of(evs, R.SESSION_CLOSE)}
        assert closes[s1]["bytes_in"] == 2 * 12 and closes[s1]["bytes_out"] == 2 * 11, closes
        assert closes[s1]["reason"] == "closed by master", closes
        print("masters: requests and replies in the requester's name, unit + tid  OK")
    finally:
        await device.close()
        hist.close()


async def t_writes_and_test_read() -> None:
    hist, device = Hist(), await Slave().start()
    try:
        async with running(gateway(free_port()), device, hist) as runner:
            point = ModbusPoint(name="sp", unit=1, fn=3, address=7, writable=True)
            done: asyncio.Future = asyncio.get_running_loop().create_future()
            runner._write_soon(point, 42, lambda err, value: done.set_result((err, value)),
                               source="MQTT gw/sp/set")
            assert await asyncio.wait_for(done, 5) == (None, 107), done
            spark: asyncio.Future = asyncio.get_running_loop().create_future()
            runner._write_soon(point, 43, lambda err, value: spark.set_result(err),
                               source="Sparkplug DCMD")
            assert await asyncio.wait_for(spark, 5) is None
            web = Session(hist.line, "web", "10.0.0.7", "ali", "operator", action="modbus-read")
            rows = await runner.read_now([ModbusPoint(name="t", unit=2, fn=3, address=1)],
                                         session=web)
            web.close("done")
            assert rows[0][1] == 201, rows
        evs = hist.events()
        mq = of(evs, R.SESSION_OPEN, kind="mqtt")
        sp = of(evs, R.SESSION_OPEN, kind="sparkplug")
        assert len(mq) == 1 and len(sp) == 1, evs
        by = {}
        for e in evs:
            if e.type == R.TO_DEVICE:
                by.setdefault(e.sid, []).append((modbus.rtu_unwrap(e.data)[1][0], e.meta))
        assert by[mq[0].sid] == [(6, {"point": "sp"}), (3, {"point": "sp"})], by
        assert by[sp[0].sid] == [(6, {"point": "sp"}), (3, {"point": "sp"})], by
        web_sid = of(evs, R.SESSION_OPEN, kind="web")[0].sid
        assert by[web_sid] == [(3, None)], by
        assert of(evs, R.SESSION_OPEN, kind="web")[0].attrs["user"] == "ali"
        replies = [e for e in evs if e.type == R.FROM_DEVICE]
        # (0, ser2netweb's own: the one read before the first write, for an adapter's echo)
        assert {e.sid for e in replies} == {0, mq[0].sid, sp[0].sid, web_sid}, replies
        assert by[0] == [(3, None)], by
        closes = {e.sid: e.attrs for e in of(evs, R.SESSION_CLOSE)}
        assert closes[mq[0].sid]["reason"] == "mapping stopped" and \
            closes[mq[0].sid]["writes"] == 1, closes
        print("mqtt / sparkplug writes and the form's test read: in their sessions' names  OK")
    finally:
        await device.close()
        hist.close()


async def t_poll() -> None:
    hist, device = Hist(), await Slave().start()
    try:
        m = gateway(free_port(), mqtt={"enabled": True, "host": "127.0.0.1",
                                       "port": free_port(), "base_topic": "gw"},
                    modbus_poll={"interval_s": 0.2,
                                 "points": [{"name": "p", "unit": 1, "fn": 3, "address": 3}]})
        async with running(m, device, hist) as runner:
            await until(lambda: runner.status.points and runner.status.points[0]["value"] == 103)
        evs = hist.events()
        polled = [e for e in evs if e.type in (R.TO_DEVICE, R.FROM_DEVICE)]
        assert polled and all(e.sid == 0 and not e.meta for e in polled), polled
        print("the poll: ser2netweb's own, session 0  OK")
    finally:
        await device.close()
        hist.close()


def main() -> int:
    for t in (t_masters, t_writes_and_test_read, t_poll):
        asyncio.run(t())
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
