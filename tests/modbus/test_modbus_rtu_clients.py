"""options.modbus_client_framing: masters that speak RTU over TCP beside Modbus/TCP ones.

  * request_framing: RTU is tried first (01 03 00 00 00 02 C4 0B reads as Modbus/TCP too);
    of all 65536 transaction ids a Modbus/TCP read passes as Modbus/TCP, but for the few
    whose bytes really are an RTU request with a right CRC; split frames wait, bytes that are
    neither are refused;
  * RequestReader: random RTU requests cut anywhere and joined come out whole, one of unknown
    length ends at a pause;
  * the gateway over real sockets: both kinds of masters on one bus with "auto", an answer has
    the unit id as sent and a CRC, a silent unit gives exception 0x0B, a broadcast no answer,
    the unit map and read-only apply, a wrong CRC drops the master; "tcp" is as before and its
    log says when a master speaks RTU; the history session names the framing.

Run: python3 tests/modbus/test_modbus_rtu_clients.py
"""
import asyncio
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tests.modbus import test_modbus_gateway as g
from ser2netweb.config import ConfigError, MappingConfig
from ser2netweb.engine import modbus

READ = bytes.fromhex("0300000002")
USER = bytes([0x41, 9, 8, 7])       # a user-defined function: its length is not known


def test_framing():
    rtu = modbus.rtu_wrap(1, READ)
    assert rtu.hex() == "010300000002c40b" and modbus.request_framing(rtu) == "rtu"
    assert modbus.take_tcp_adu(bytearray(rtu)) is not None      # (why RTU is tried first)
    passed = 0
    for txn in range(0x10000):
        adu = modbus.build_tcp_adu(txn, 1, READ)
        got = modbus.request_framing(adu) or modbus.request_framing(adu, True)
        passed += got != "tcp"
    assert passed <= 2, passed
    for pdu in (READ, bytes.fromhex("10000000020400010002"), bytes.fromhex("0f0000000a02cd01"),
                bytes.fromhex("2b0e0100"), USER):
        frame = modbus.rtu_wrap(1, pdu)
        for cut in range(1, len(frame)):
            assert modbus.request_framing(frame[:cut]) in ("", "tcp") and (
                pdu[0] == 3 or modbus.request_framing(frame[:cut]) == ""), (pdu, cut)
        assert modbus.request_framing(frame) == "rtu", pdu
    adu = modbus.build_tcp_adu(7, 1, READ)
    for cut in range(1, len(adu)):
        assert modbus.request_framing(adu[:cut]) == "", cut
    for junk in (b"GET / HTTP/1.1\r\n", b"\x01\x03\x00\x01\x00\x02\x00\x00"):
        try:
            modbus.request_framing(junk, True)
            raise AssertionError(junk)
        except ValueError:
            pass
    print(f"told by the first request ({passed} of 65536 Modbus/TCP ids read as RTU)  OK")


def test_reader():
    rng = random.Random(139)
    for i in range(300):
        frames = []
        for _ in range(rng.randint(1, 5)):
            fc = rng.choice((1, 3, 5, 6, 7, 15, 16, 22, 23))
            n = rng.randint(1, 20)
            body = {7: b"", 15: bytes(4) + bytes([n]) + rng.randbytes(n),
                    16: bytes(4) + bytes([n]) + rng.randbytes(n), 22: rng.randbytes(6),
                    23: rng.randbytes(8) + bytes([n]) + rng.randbytes(n)}.get(
                        fc, rng.randbytes(4))
            frames.append((rng.randint(0, 247), bytes([fc]) + body))
        line = b"".join(modbus.rtu_wrap(u, p) for u, p in frames)
        reader, got = modbus.RequestReader(rng.choice(("rtu", "auto"))), []
        while line:
            n = rng.randint(1, 12)
            reader.buf += line[:n]
            line = line[n:]
            while (request := reader.take()) is not None:
                got.append(request)
        assert got == [(None, *f) for f in frames], (i, frames, got)
    reader = modbus.RequestReader("rtu")
    reader.buf += modbus.rtu_wrap(1, USER)
    assert reader.take() is None and reader.wants_pause
    assert reader.take(quiet=True) == (None, 1, USER) and not reader.wants_pause
    reader.buf += bytes(300)
    reader.buf[1] = 0x41
    try:
        reader.take()
        raise AssertionError("300 bytes are no request")
    except ValueError:
        pass
    print("RTU requests cut and joined anywhere come out whole  OK")


async def rtu_request(r, w, unit, pdu, parts=1):
    frame = modbus.rtu_wrap(unit, pdu)
    step = max(1, len(frame) // parts)
    for i in range(0, len(frame), step):
        w.write(frame[i:i + step])
        await w.drain()
        await asyncio.sleep(0.01 if parts > 1 else 0)
    head = await asyncio.wait_for(r.readexactly(3), 5)
    rest = await asyncio.wait_for(r.readexactly(
        (modbus.rtu_reply_length(head) or len(frame)) - 3), 5)
    got, reply = modbus.rtu_unwrap(head + rest)
    assert got == unit, (got, unit)
    return reply


async def test_gateway():
    slave = await asyncio.start_server(g.fake_rtu_slave, "127.0.0.1", 0)
    port = slave.sockets[0].getsockname()[1]
    logs = []
    async with g.running_gateway(port, logs, {"modbus_client_framing": "auto",
                                              "modbus_unit_map": {"255": 1}}) as (runner, gwp):
        closed = []
        runner.history = Line(closed)
        rr, rw = await asyncio.open_connection("127.0.0.1", gwp)
        tr, tw = await asyncio.open_connection("127.0.0.1", gwp)
        for i in range(5):
            a, b = await asyncio.gather(
                rtu_request(rr, rw, 1, READ, parts=1 + i), g.request(tr, tw, i, 1))
            assert a == b == g.SLAVE_RESPONSE_PDU, (a, b)
        assert await rtu_request(rr, rw, 255, READ) == g.SLAVE_RESPONSE_PDU   # (unit map)
        assert await rtu_request(rr, rw, g.SILENT_UNIT, READ) == g.TIMEOUT_PDU
        # two in one packet; a broadcast before them gets no answer
        rw.write(modbus.rtu_wrap(0, bytes.fromhex("0600010002")) + modbus.rtu_wrap(1, READ) * 2)
        want = modbus.rtu_wrap(1, g.SLAVE_RESPONSE_PDU)
        assert await asyncio.wait_for(rr.readexactly(2 * len(want)), 5) == want * 2
        assert sum("speaks RTU over TCP" in m for m in logs) == 1, logs
        rw.write(b"\x01\x03\x00\x00\x00\x02\x00\x00")
        assert await asyncio.wait_for(rr.read(), 5) == b""
        assert await g.wait_for(lambda: any("bad RTU framing" in m for m in logs)), logs
        tw.close()
    assert await g.wait_for(lambda: len(closed) == 2), closed
    assert sorted(c.get("framing", "") for c in closed) == ["", "rtu"], closed
    # rtu alone, read-only
    async with g.running_gateway(port, None, {"modbus_client_framing": "rtu"},
                                 read_only=True) as (_runner, gwp):
        r, w = await asyncio.open_connection("127.0.0.1", gwp)
        assert await rtu_request(r, w, 1, bytes.fromhex("0600010002")) == b"\x86\x01"
        assert await rtu_request(r, w, 1, READ) == g.SLAVE_RESPONSE_PDU
        w.close()
    # tcp, the default: refused as before, and the log says what it reads as
    logs = []
    async with g.running_gateway(port, logs) as (_runner, gwp):
        r, w = await asyncio.open_connection("127.0.0.1", gwp)
        w.write(modbus.rtu_wrap(1, bytes.fromhex("0300100002")))
        assert await asyncio.wait_for(r.read(), 5) == b""
        assert await g.wait_for(lambda: any("reads as RTU over TCP" in m for m in logs)), logs
        w.close()
    slave.close()
    print("Modbus/TCP and RTU over TCP masters on one bus  OK")


class Line:
    """A history line that keeps what sessions are closed with."""
    store = object()

    def __init__(self, closed):
        self.closed = closed

    def open_session(self, *_a, **_k):
        return 1

    def close_session(self, _sid, _reason="", **counters):
        self.closed.append(counters)

    def __getattr__(self, _name):
        return lambda *_a, **_k: None


def test_setting():
    def mapping(value):
        return MappingConfig.from_dict({
            "name": "mb", "serial": {"port": "/dev/ttyX"},
            "network": {"protocol": "modbus", "port": 1502, "bind_ip": "127.0.0.1"},
            "options": {"modbus_client_framing": value}})
    for value in ("tcp", "rtu", "auto"):
        mapping(value).validate_input()
    assert MappingConfig().options.modbus_client_framing == "tcp"
    try:
        mapping("ascii").validate_input()
        raise AssertionError("framing 'ascii' accepted")
    except ConfigError as e:
        assert "tcp, rtu, auto" in str(e), e
    print("the setting: tcp (default) | rtu | auto  OK")


async def main():
    test_framing()
    test_reader()
    await test_gateway()
    test_setting()
    print("\nMODBUS RTU CLIENTS OK")


if __name__ == "__main__":
    asyncio.run(main())
