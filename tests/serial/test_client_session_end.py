"""How a TCP client's session ends while its data, a BREAK or a setting waits for the port.

On a stand-in port that takes data only as fast as the test says (tests/_slowport.py), with
clients over loopback:
  - the idle timeout does not run while the port goes on taking the client's data; it does
    when the port takes nothing;
  - a client that sends a job and closes has all of it written, also when the device talks
    back meanwhile (which can't be delivered any more);
  - a client that left while the port takes nothing frees its slot: at once when its
    connection was reset, after the keepalive's window when it closed it; what it sent and
    was not written is counted as dropped; a connect-out link is made again;
  - a kicked client's session is over at once: none pile up in the client list, and its
    waiting setting change is not made under the next client;
  - many BREAKs in one go are one, and end with the client;
  - a port that goes away while a client's data waits for it leaves the client connected;
  - a graceful close (closeon) delivers what is queued although the client sends something
    meanwhile, and cuts off one that reads nothing;
  - RFC 2217: what a client wrote goes out at its own settings: the port is put back
    (rfc2217_restore_on_disconnect), and the next client's setting made, once it has; a
    client that comes by kicking the one before it finds the mapping's settings too;
  - a client that gave up waiting for the port does not take a connected one's place.

Run: python3 tests/serial/test_client_session_end.py
"""
import asyncio
import os
import select
import socket
import struct
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._device import port_of, until
from tests._slowport import SlowPort, running

from ser2netweb.config import MappingConfig
from ser2netweb.engine import bridge

IAC, BRK = 255, 243


def mapping(protocol="raw", options=None, **net):
    # (a silent or gone peer is given 2 s)
    return MappingConfig.from_dict({
        "name": "m", "serial": {"port": "/dev/ttySLOW", "baudrate": 9600},
        "network": {"mode": "server", "protocol": protocol, "bind_ip": "127.0.0.1", "port": 0,
                    "keepalive_idle_s": 1, "keepalive_interval_s": 1, "keepalive_count": 1,
                    **net},
        "options": options or {}})


async def connect(runner):
    return await asyncio.open_connection("127.0.0.1", port_of(runner))


def ended(logs):
    return [ln for ln in logs if "client disconnected" in ln]


async def _idle_in_transfer():
    port, logs = SlowPort(), []
    async with running(mapping(options={"idle_timeout_s": 2}), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, w = await connect(runner)
        w.write(b"f" * 150000)
        port.pace(8000)  # (48 KiB until the port takes more: 6 s)
        await until(lambda: len(port.heard) > 40000, 20)
        assert not ended(logs), ended(logs)
        port.pace(0)     # the port takes nothing any more: the timeout runs
        await until(lambda: ended(logs), 10)
        assert "idle timeout" in ended(logs)[0], ended(logs)
        w.close()


def test_idle_in_transfer():
    asyncio.run(_idle_in_transfer())
    print("idle timeout: not while the port takes the client's data, but when it takes "
          "nothing  OK")


async def _job_and_close():
    port, logs = SlowPort(), []
    async with running(mapping(), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        job = os.urandom(150000)
        _r, w = await connect(runner)
        w.write(job)
        await w.drain()
        w.close()
        await until(lambda: next(iter(runner._clients)).reader._eof)
        for _ in range(4):  # (the first is still accepted for the closed connection)
            port.say(b"ok\r\n")
            await asyncio.sleep(0.1)
        port.pace(400_000)
        await until(lambda: len(port.heard) == len(job) or ended(logs) and not port.waiting)
        assert len(port.heard) == len(job), (len(port.heard), ended(logs))
        assert bytes(port.heard) == job and runner.status.bytes_dropped == 0
        await until(lambda: ended(logs))
        assert ended(logs)[0].endswith("closed by peer (0 total)"), ended(logs)


def test_job_and_close():
    asyncio.run(_job_and_close())
    print("a job sent and closed: all of it written although the device talks back  OK")


async def _left_while_blocked():
    port, logs = SlowPort(), []
    async with running(mapping(), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, w = await connect(runner)
        w.write(b"a" * 150000)
        await w.drain()
        w.close()
        await until(lambda: runner.status.client_count == 1)
        await until(lambda: runner.status.client_count == 0, 8)
        st = runner.status
        assert st.bytes_out + st.bytes_dropped == 150000, (st.bytes_out, st.bytes_dropped)
        _r, w = await connect(runner)
        await until(lambda: runner.status.client_count == 1)
        w.close()
        if hasattr(select, "poll"):  # (POSIX: the reset is seen unread)
            await until(lambda: runner.status.client_count == 0, 8)
            s = await asyncio.to_thread(socket.create_connection, ("127.0.0.1", port_of(runner)))
            s.setblocking(False)
            await until(lambda: runner.status.client_count == 1)
            sent = 0
            for _ in range(50):
                try:
                    sent += s.send(b"b" * 65536)
                except BlockingIOError:
                    await asyncio.sleep(0.01)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            s.close()
            await until(lambda: runner.status.client_count == 0, 3)
            assert "reset" in ended(logs)[-1], ended(logs)


async def _connect_out_left():
    port, logs, links = SlowPort(), [], []

    async def serve(reader, writer):
        links.append(writer)
        if len(links) == 1:
            writer.write(b"s" * 120000)
            await writer.drain()
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    m = mapping(mode="client", remote_host="127.0.0.1",
                remote_port=server.sockets[0].getsockname()[1])
    try:
        async with running(m, port, logs):
            await until(lambda: len(links) >= 2, 10)
    finally:
        server.close()
        for w in links:
            w.close()


def test_left_while_blocked():
    asyncio.run(_left_while_blocked())
    asyncio.run(_connect_out_left())
    print("a client that left while the port takes nothing frees its slot, what it sent is "
          "counted as dropped; a connect-out link is made again  OK")


def sb(command, *data):
    return bytes([IAC, 250, 44, command, *data, IAC, 240])


async def _kicked():
    port, logs = SlowPort(), []
    async with running(mapping(kick_old_user=True), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        await runner.serial_write(b"x" * 65000, "test")
        for _ in range(12):
            _r, w = await connect(runner)
            w.write(b"poll" * 400)
            await w.drain()
            await asyncio.sleep(0.02)
            w.close()
        await until(lambda: runner.status.client_count <= 1, 3)
    port, logs = SlowPort(), []
    async with running(mapping("rfc2217", kick_old_user=True), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, a = await connect(runner)
        a.write(b"d" * 5000 + sb(1, 0, 0, 0x04, 0xB0))  # its data, then 1200 baud
        await until(lambda: len(port.waiting) == 5000)
        _r, b = await connect(runner)
        b.write(sb(1, 0, 0, 0xE1, 0))                    # 57600 baud
        await until(lambda: port.serial.baudrate == 57600)
        await asyncio.sleep(bridge.SETTLE_MAX_S + 0.5)
        rates = [e[1] for e in port.events if e[0] == "baudrate"]
        assert rates == [57600], rates
        a.close()
        b.close()


def test_kicked():
    asyncio.run(_kicked())
    print("a kicked client's session ends at once: not listed any more, its waiting setting "
          "change not made  OK")


async def _many_breaks():
    port, logs = SlowPort(), []

    def breaks():
        return sum(e[:2] == ("break_condition", True) for e in port.events)

    async with running(mapping("telnet"), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, w = await connect(runner)
        w.write(bytes([IAC, BRK]) * 2000)
        await until(lambda: breaks() == 1)
        w.close()
        await until(lambda: runner.status.client_count == 0, 3)
        assert breaks() == 1, breaks()
        # with data in between: a few per read, none left over for the next client
        _r, w = await connect(runner)
        w.write(bytes([ord("x"), IAC, BRK]) * 1000)
        await w.drain()
        w.close()
        port.pace(100_000)
        await until(lambda: runner.status.client_count == 1)
        await until(lambda: runner.status.client_count == 0, 10)
        assert breaks() <= 1 + bridge.BREAKS_PER_READ, breaks()
        # the ones a client asks for one after the other are all sent
        before = breaks()
        _r, w = await connect(runner)
        for i in range(3):
            w.write(bytes([IAC, BRK]))
            await until(lambda i=i: breaks() == before + i + 1)
        w.close()


def test_many_breaks():
    asyncio.run(_many_breaks())
    print("many BREAKs in one go: a few at most, and none after their client left  OK")


async def _unplugged_mid_write():
    port, logs = SlowPort(), []
    async with running(mapping(), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, w = await connect(runner)
        w.write(b"f" * 200000)
        await until(lambda: len(port.waiting) > 65536)
        port.fail(OSError(22, "ClearCommError failed"))
        await until(lambda: runner.status.open_failures >= 2)
        assert runner.status.client_count == 1, ended(logs)
        port.present = True
        await until(lambda: runner._link.is_open)
        w.write(b"again")
        await until(lambda: port.waiting.endswith(b"again"))
        w.close()


def test_unplugged_mid_write():
    asyncio.run(_unplugged_mid_write())
    print("the port goes away while a client's data waits for it: the client stays "
          "connected  OK")


async def _fill(port, conn):
    """The device talks until the client's queue fills up (the sockets take the first
    part); how much it said."""
    # (small socket buffers: whether the client reads shows at once)
    conn.writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    size, end = 0, asyncio.get_running_loop().time() + 20
    while conn._out.qsize() < 20:
        assert asyncio.get_running_loop().time() < end, "the client's queue stays empty"
        port.say(b"o" * 16384)
        size += 16384
        await asyncio.sleep(0.001)
    return size


async def _graceful_close():
    with mock.patch.object(bridge, "TCP_CLOSE_TIMEOUT_S", 1.0):
        port, logs = SlowPort(), []
        async with running(mapping(options={"closeon": "LOGOUT"}), port, logs) as runner:
            await until(lambda: runner._link.is_open)
            # a client that sends something while its output still goes out
            r, w = await connect(runner)
            await until(lambda: runner.status.client_count == 1)
            conn = next(iter(runner._clients))
            size = await _fill(port, conn)
            port.say(b"LOGOUT")
            await until(lambda: conn.closing)
            w.write(b"\r")
            await asyncio.sleep(0.2)
            got = 0
            while data := await asyncio.wait_for(r.read(65536), 30):
                got += len(data)
            assert got == size + 6, (got, size + 6)
            w.close()
            await until(lambda: runner.status.client_count == 0)
            # one that reads nothing: cut off
            r, w = await connect(runner)
            await until(lambda: runner.status.client_count == 1)
            await _fill(port, next(iter(runner._clients)))
            port.say(b"LOGOUT")
            await until(lambda: runner.status.client_count == 0, 6)
            w.close()


async def _sends_after_the_close():
    """What the client sends once everything is out for it, before it has read that."""
    port, logs = SlowPort(), []
    async with running(mapping(options={"closeon": "LOGOUT"}), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        sock = socket.create_connection(("127.0.0.1", port_of(runner)))
        try:
            await until(lambda: runner.status.client_count == 1)
            port.say(b"o" * 100_000 + b"LOGOUT")
            await until(lambda: next(iter(runner._clients), None) is None
                        or next(iter(runner._clients)).closing)
            await asyncio.sleep(0.3)   # (all of it is in the sockets' buffers)
            for _ in range(3):
                sock.sendall(b"\r")
                await asyncio.sleep(0.05)
            sock.settimeout(5)

            def read():
                got = 0
                while data := sock.recv(4096):
                    got += len(data)
                return got
            got = await asyncio.to_thread(read)
            assert got == 100_006, got
            # it has seen the end and does not close: its slot is free all the same
            await until(lambda: runner.status.client_count == 0, 6)
        finally:
            sock.close()
        # one that closes frees it at once
        r, w = await connect(runner)
        await until(lambda: runner.status.client_count == 1)
        port.say(b"LOGOUT")
        assert await asyncio.wait_for(r.read(), 10) == b"LOGOUT"
        w.close()
        await until(lambda: runner.status.client_count == 0, bridge.CLOSE_LINGER_S / 2)


def test_graceful_close():
    asyncio.run(_graceful_close())
    asyncio.run(_sends_after_the_close())
    print("closeon: what is queued is delivered although the client sends something; one "
          "that reads nothing is cut off  OK")


def baud(rate):
    return sb(1, *struct.pack("!I", rate))


async def _restore_after_the_data():
    port, logs = SlowPort(), []
    async with running(mapping("rfc2217", options={
            "rfc2217_restore_on_disconnect": True, "closestr": "BYE"}), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, w = await connect(runner)
        w.write(baud(19200) + b"d" * 3000)
        await until(lambda: len(port.waiting) == 3000)
        w.close()
        await until(lambda: runner.status.client_count == 0)
        await asyncio.sleep(0.3)
        assert port.serial.baudrate == 19200, "put back under the client's data"
        port.pace(8000)
        await until(lambda: port.serial.baudrate == 9600)
        assert port.events[-1] == ("baudrate", 9600, 0), port.events
        await until(lambda: port.heard.endswith(b"dBYE"))
        # the device takes nothing: the next client is not kept waiting for long
        port.pace(0)
        _r, w = await connect(runner)
        w.write(baud(19200) + b"d" * 3000)
        await until(lambda: len(port.waiting) == 3000)
        w.close()
        await until(lambda: runner.status.client_count == 0)
        _r, w = await connect(runner)
        w.write(b"next")
        await until(lambda: port.waiting.endswith(b"next"), bridge.SETTLE_MAX_S + 3)
        assert port.serial.baudrate == 9600, port.serial.baudrate
        w.close()


async def _next_clients_setting():
    port, logs = SlowPort(), []
    async with running(mapping("rfc2217"), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, w = await connect(runner)
        w.write(b"d" * 3000)
        await until(lambda: len(port.waiting) == 3000)
        w.close()
        await until(lambda: runner.status.client_count == 0)
        port.pace(4000)
        _r, w = await connect(runner)
        w.write(baud(57600))
        await until(lambda: port.serial.baudrate == 57600)
        assert port.events[-1] == ("baudrate", 57600, 0), port.events
        w.close()


async def _restore_for_a_kicking_client():
    port, logs = SlowPort(), []
    async with running(mapping("rfc2217", options={"rfc2217_restore_on_disconnect": True},
                               kick_old_user=True), port, logs) as runner:
        await until(lambda: runner._link.is_open)
        _r, a = await connect(runner)
        a.write(baud(57600))
        await until(lambda: port.serial.baudrate == 57600)
        r, b = await connect(runner)
        b.write(baud(0))  # (asks for the rate)
        reply = bytes([IAC, 250, 44, 101]) + struct.pack("!I", 9600)
        got = b""
        while reply not in got:
            data = await asyncio.wait_for(r.read(4096), 5)
            assert data, got
            got += data
            assert struct.pack("!I", 57600) not in got, "the kicked client's rate"
        assert port.serial.baudrate == 9600
        a.close()
        b.close()


def test_rfc2217_settings_and_data():
    asyncio.run(_restore_after_the_data())
    asyncio.run(_next_clients_setting())
    asyncio.run(_restore_for_a_kicking_client())
    print("RFC 2217: a client's data goes out at its own settings, also when it leaves or "
          "another one takes its place; then the mapping's are back  OK")


async def _left_while_waiting():
    """The port is away: a newcomer waits for it and gives up. Once it is back, the client
    that stayed connected keeps its place."""
    for protocol, sends in (("rfc2217", baud(0)), ("raw", b"")):
        port, logs = SlowPort(), []
        m = mapping(protocol, kick_old_user=True, options={"rfc2217_net_timeout_s": 5})
        async with running(m, port, logs) as runner:
            await until(lambda: runner._link.is_open)
            _r, a = await connect(runner)
            await until(lambda: runner.status.client_count == 1)
            port.fail(OSError(5, "I/O error"))
            await until(lambda: runner.status.open_failures)
            runner.mapping.network.open_on_connect = protocol == "raw"  # (it waits, too)
            _r, b = await connect(runner)
            await until(lambda: runner._pending == 1)
            b.write(sends)
            await b.drain()
            b.close()
            await asyncio.sleep(0.2)
            port.present = True
            await until(lambda: runner._link.is_open and runner._pending == 0)
            await asyncio.sleep(0.2)
            assert runner.status.client_count == 1 and not ended(logs), logs
            assert not any("kicking" in ln for ln in logs), logs
            # one that sent something for the device before it left is served
            if protocol == "raw":
                port.present = False
                port.fail(OSError(5, "I/O error"))
                await until(lambda: not runner._link.is_open)
                _r, b = await connect(runner)
                await until(lambda: runner._pending == 1)
                b.write(b"job")
                await b.drain()
                b.close()
                await asyncio.sleep(0.2)
                port.present = True
                await until(lambda: port.waiting == b"job")
            a.close()


def test_left_while_waiting():
    asyncio.run(_left_while_waiting())
    print("a client that left while it waited for the port takes nobody's place  OK")


def main():
    test_idle_in_transfer()
    test_job_and_close()
    test_left_while_blocked()
    test_kicked()
    test_many_breaks()
    test_unplugged_mid_write()
    test_graceful_close()
    test_rfc2217_settings_and_data()
    test_left_while_waiting()
    print("\nPASS: a client's session ends when the client does")


if __name__ == "__main__":
    main()
