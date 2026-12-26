"""A serial port's life around its edges: closing with output left, failing at once, hints.

  - a stop that comes while a port is being closed (its output still going out) closes it
    all the same: on an open-on-connect mapping after its last client, and on a
    serial-to-serial bridge that lost its other port; what was dropped is counted;
  - a port that opens and fails at once is tried ever less often and does not log two lines
    at every attempt, one that worked in between is retried soon; the same on a
    serial-to-serial bridge;
  - an error while the hint for a failed open is worked out ends neither the retries nor a
    stop; a task that died is named by the stop, which goes on;
  - open on connect: the port stays open after the linger until the device has taken what
    the last client sent; one that takes nothing is closed, what it dropped is counted;
    with rfc2217_restore_on_disconnect the close string still follows, at the mapping's
    settings.
Skipped on Windows: the parts on PTYs.

Run: python3 tests/serial/test_port_closing.py
"""
import asyncio
import contextlib
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests import _slowport
from tests._device import FakeSerial, port_of, until

from ser2netweb.config import MappingConfig
from ser2netweb.engine import bridge, serial_io, serial_link
from ser2netweb.engine.bridge import MappingRunner

POSIX = os.name == "posix"


def mapping(path="/dev/ttyFAKE", options=None, serial=None, **net):
    return MappingConfig.from_dict({
        "name": "m", "serial": {"port": path, "baudrate": 115200, **(serial or {})},
        "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": 0,
                    **net},
        "options": options or {}})


class Pty:
    def __init__(self):
        import tty
        self.master, slave = os.openpty()
        tty.setraw(slave)
        self.path = os.ttyname(slave)
        os.close(slave)

    def close(self):
        with contextlib.suppress(OSError):
            os.close(self.master)


class Client:
    """Who wants the port of an open-on-connect mapping."""
    seq, peer, connected_at, priority, closing = 1, "10.0.0.1:1", 0.0, False, False

    def kick(self, reason=""):
        pass

    def feed_from_serial(self, data):
        pass


async def can_open(path):
    """Another start of the mapping: "" when the port can be opened (exclusively), else
    why not."""
    try:
        _r, w, _s, _d = await serial_io.open_serial(mapping(path).serial)
    except Exception as e:
        return str(e)
    await serial_link.close_stream(w)
    return ""


# ------------------------------------------------------------ a stop during a close
async def _stop_while_closing_on_demand():
    p, logs = Pty(), []
    r = MappingRunner(mapping(p.path, open_on_connect=True, port_linger_s=0),
                      logger=logs.append)
    try:
        r._serial_task = asyncio.create_task(r._serial_on_demand())
        client = Client()
        r._clients.add(client)
        r._refresh_clients()
        await until(lambda: r._link.is_open)
        await r.serial_write(b"x" * 40000, "client")  # (the device takes nothing)
        r._clients.clear()
        with mock.patch.multiple(bridge, PORT_STALL_S=0.1, PORT_STALL_MAX_S=0.1):
            r._refresh_clients()
            await until(lambda: r._link.writer is None)   # the close is under way
        await asyncio.wait_for(r.stop(), 10)
        why = await can_open(p.path)
        assert not why, why
        assert r.status.bytes_dropped > 0, "what the close dropped is not counted"
        assert any("serial close: dropped" in ln for ln in logs), logs
    finally:
        p.close()


async def _stop_while_closing_pair():
    a, b, logs = Pty(), Pty(), []
    r = MappingRunner(MappingConfig.from_dict({
        "name": "pair", "kind": "serialbridge", "serial": {"port": a.path},
        "serial_b": {"port": b.path}}), logger=logs.append)
    try:
        await r.start()
        await until(lambda: r.status.devices)
        os.set_blocking(b.master, False)
        end = time.monotonic() + 5  # B sends until A's device, which takes nothing, is full
        while r.status.bytes_out < 40000 and time.monotonic() < end:
            with contextlib.suppress(BlockingIOError):
                os.write(b.master, b"y" * 3000)
            await asyncio.sleep(0.01)
        b.close()  # B is unplugged
        await until(lambda: r.status.device_lost)
        await asyncio.sleep(0.2)                      # A's close is under way
        await asyncio.wait_for(r.stop(), 10)
        why = await can_open(a.path)
        assert not why, why
    finally:
        a.close()
        b.close()


def test_stop_while_a_port_closes():
    if not POSIX:
        print("SKIP: a stop while a port closes (PTYs)")
        return
    asyncio.run(_stop_while_closing_on_demand())
    asyncio.run(_stop_while_closing_pair())
    print("a stop while a port closes: it is closed, and can be opened again  OK")


# ------------------------------------------------------------ a port that fails at once
class FailingPorts:
    """serial_io.open_serial's stand-in: a port that opens and fails 10 ms later, after it
    sent ``says`` (when that is not empty)."""

    def __init__(self, says=b""):
        self.says = says
        self.opens = 0

    async def open(self, settings):
        self.opens += 1
        loop, reader = asyncio.get_running_loop(), asyncio.StreamReader()
        if self.says:
            reader.feed_data(self.says)

        def fail():
            # (what it sent is read first. Where the loop's clock ticks in 15.6 ms steps,
            # Windows before Python 3.13, the 10 ms can be over at once)
            if self.says and reader._buffer:
                loop.call_later(0.001, fail)
            else:
                reader.set_exception(OSError(5, "Input/output error"))
        loop.call_later(0.01, fail)
        return reader, _Writer(), FakeSerial(), settings.port


class FailingPairs(FailingPorts):
    """A bridge's two ports: in one round both fail at the same time, in the next only the
    first one does (the bridge closes the other then)."""

    async def open(self, settings):
        self.opens += 1
        reader = asyncio.StreamReader()
        if self.opens % 2:
            self.first = reader
        else:
            failing = [self.first, reader] if self.opens % 4 else [self.first]
            asyncio.get_running_loop().call_later(0.01, lambda: [
                r.set_exception(OSError(5, "Input/output error")) for r in failing])
        return reader, _Writer(), FakeSerial(), settings.port


class _Writer:
    def __init__(self):
        self.transport, self.closed = self, False

    def write(self, data):
        pass

    async def drain(self):
        pass

    def is_closing(self):
        return self.closed

    def abort(self):
        self.closed = True

    async def wait_closed(self):
        pass


def _pair_mapping():
    return MappingConfig.from_dict({
        "name": "pair", "kind": "serialbridge", "serial": {"port": "/dev/ttyFA"},
        "serial_b": {"port": "/dev/ttyFB"}})


async def _attempts(m, says=b"", rounds=8, kind=FailingPorts):
    """The mapping on a port that fails at once, until ``rounds`` opens: (the backoff's
    delay before each further attempt, log lines)."""
    ports, logs, delays = kind(says), [], []

    async def wait(self, stop):
        delays.append(self.pause())
        await asyncio.sleep(0.01)
        return not stop.is_set()

    r = MappingRunner(m, logger=logs.append)
    with mock.patch.object(serial_io, "open_serial", ports.open), \
            mock.patch.object(serial_link.Backoff, "wait", wait):
        await r.start()
        await until(lambda: len(delays) >= rounds)
        await asyncio.wait_for(r.stop(), 10)
    return delays[:rounds], logs


async def _fails_at_once():
    for m, opened in ((mapping(), "serial open:"), (_pair_mapping(), "serial bridge open:")):
        delays, logs = await _attempts(m)
        assert max(delays) >= 10, delays
        lines = [ln for ln in logs if ln.startswith((opened, "serial error", "serial bridge err"))]
        assert len(lines) <= 5, lines
        # a device that says something each time has worked: no slower retries
        delays, _logs = await _attempts(m, says=b"hello")
        assert max(delays) < 1, delays
    # the same error of one side or of both: the same text, not a new line at each attempt
    delays, logs = await _attempts(_pair_mapping(), kind=FailingPairs)
    assert max(delays) >= 10, delays
    errors = [ln for ln in logs if ln.startswith("serial bridge error")]
    assert len(errors) <= 2 and set(errors) == {
        "serial bridge error: [Errno 5] Input/output error"}, errors


async def _steady_again():
    """A port that failed at once a few times and then stays open: the log says so once it
    has, with how long it was away, and its next loss is a new one."""
    logs = []
    failures = serial_link.FailureLog(logs.append, "serial error")
    backoff = serial_link.Backoff(cap=0.1)
    steady = serial_link.Steadiness(backoff, failures)

    def say():
        logs.append("open" + failures.recovered())

    for _ in range(4):
        steady.opened(0, say)
        steady.lost(0)
        failures.failed("I/O error")
    assert steady.quiet and logs[-1] == "serial error: I/O error", logs
    n = len(logs)
    steady.opened(0, say)
    assert len(logs) == n, "said before the port stayed open"
    await until(lambda: len(logs) > n)
    assert logs[-1].startswith("open (back after"), logs
    steady.lost(0)
    assert not steady.quiet and backoff.pause() < 1
    assert failures.failed("I/O error") is True, "a new failure"


def test_fails_at_once():
    asyncio.run(_fails_at_once())
    asyncio.run(_steady_again())
    print("a port that opens and fails at once: tried ever less often, said once  OK")


# ------------------------------------------------------------ hints and dead tasks
async def _hint_fails():
    for m in (mapping(), _pair_mapping()):
        logs, opens = [], []

        async def refuse(settings):
            opens.append(settings.port)
            raise OSError(16, "Could not exclusively lock port")

        def broken(e, settings):
            raise OverflowError("Python int too large to convert to C int")

        async def wait(self, stop):
            await asyncio.sleep(0.01)
            return not stop.is_set()

        r = MappingRunner(m, logger=logs.append)
        with mock.patch.object(serial_io, "open_serial", refuse), \
                mock.patch.object(serial_link, "explain", broken), \
                mock.patch("ser2netweb.engine.bridge.explain", broken, create=True), \
                mock.patch.object(serial_link.Backoff, "wait", wait):
            await r.start()
            await until(lambda: len(opens) >= 4)
            await asyncio.wait_for(r.stop(), 10)
        assert r.status.state == "stopped", r.status.state
        assert sum("no hint for the serial error" in ln for ln in logs) == 1, logs


async def _dead_task():
    logs = []
    r = MappingRunner(mapping(), logger=logs.append)

    async def dies(session):
        raise RuntimeError("can't start new thread")

    with mock.patch.object(r._link, "run", dies):
        await r.start()
        await until(lambda: r._serial_task.done())
        await asyncio.wait_for(r.stop(), 10)
    assert r.status.state == "stopped", r.status.state
    assert any("can't start new thread" in ln for ln in logs), logs


def test_hint_and_dead_task():
    asyncio.run(_hint_fails())
    asyncio.run(_dead_task())
    print("a hint that can't be worked out ends no retries; a stop names a task that died "
          "and goes on  OK")


# ------------------------------------------------------------ open on connect
async def _on_demand_slow_line():
    port, logs = _slowport.SlowPort(), []
    async with _slowport.running(mapping(open_on_connect=True, port_linger_s=0.2), port,
                                 logs) as runner:
        st = runner.status
        job = os.urandom(40000)
        _r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
        w.write(job)
        await until(lambda: st.bytes_out == len(job))
        port.pace(9000)  # (4.4 s for the job)
        w.close()
        await until(lambda: st.waiting, 20)
        assert bytes(port.heard) == job, (len(port.heard), logs)
        assert st.bytes_dropped == 0, st.bytes_dropped
        # a device that takes nothing: closed all the same, and the rest is counted
        port.pace(0)
        _r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
        w.write(b"x" * 5000)
        await until(lambda: len(port.waiting) == 5000)
        with mock.patch.multiple(bridge, PORT_STALL_S=1.0, PORT_STALL_MAX_S=1.0):
            w.close()
            await until(lambda: st.waiting, 20)
        assert st.bytes_dropped == 5000, st.bytes_dropped


async def _on_demand_restore_and_close_string():
    port, logs = _slowport.SlowPort(), []
    m = mapping(protocol="rfc2217", open_on_connect=True, port_linger_s=0.2, options={
        "rfc2217_restore_on_disconnect": True, "closestr": "BYE"})
    async with _slowport.running(m, port, logs) as runner:
        st = runner.status
        baud = bytes([255, 250, 44, 1]) + (19200).to_bytes(4, "big") + bytes([255, 240])
        _r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
        w.write(baud + b"d" * 8000)
        await until(lambda: len(port.waiting) == 8000)
        port.pace(8000)  # (1 s for the data: longer than the linger)
        w.close()
        await until(lambda: st.waiting, 20)
        assert port.heard == b"d" * 8000 + b"BYE", (len(port.heard), port.heard[-5:])
        assert port.events[-1] == ("baudrate", 115200, 0), port.events
        assert st.bytes_dropped == 0, st.bytes_dropped
        # a device that takes nothing does not keep the port open for it
        port.pace(0)
        _r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
        w.write(baud + b"x" * 5000)
        await until(lambda: len(port.waiting) == 5000)
        with mock.patch.multiple(bridge, PORT_STALL_S=1.0, PORT_STALL_MAX_S=1.0):
            w.close()
            await until(lambda: st.waiting, 20)
        assert st.bytes_dropped >= 5000, st.bytes_dropped


def test_on_demand_slow_line():
    asyncio.run(_on_demand_slow_line())
    asyncio.run(_on_demand_restore_and_close_string())
    print("open on connect: the port closes once the device has taken what the last client "
          "sent, and the close string  OK")


def main():
    test_stop_while_a_port_closes()
    test_fails_at_once()
    test_hint_and_dead_task()
    test_on_demand_slow_line()
    print("\nPASS: ports close, fail and are retried as they should")


if __name__ == "__main__":
    main()
