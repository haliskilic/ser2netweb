"""A running Modbus gateway's runner interface (ser2netweb/engine/modbus_gateway.py), as the
supervisor, the console and the port watcher use it:

  * its listener while it runs, none after stop();
  * the console is observe-only: a write is refused and nothing reaches the bus;
  * a console / hex view that leaves gets nothing more;
  * a serial device plugged in (wake_serial) is tried at once, not after the backoff;
  * a timed capture begun / ended (retrace): the trace opens and closes, the bus and the
    listener stay as they are.

Run: python3 tests/modbus/test_modbus_runner_edges.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import free_port

from ser2netweb.config import MappingConfig
from ser2netweb.engine import serial_io
from ser2netweb.engine.modbus_gateway import ModbusGatewayRunner

TMP = os.environ.get("TMPDIR") or None


class Mon:
    def __init__(self):
        self.fed, self.traffic = [], []

    def feed(self, data):
        self.fed.append(bytes(data))

    def feed_traffic(self, direction, data):
        self.traffic.append((direction, bytes(data)))

    def close(self):
        pass

    def end(self):
        pass


async def until(cond, t=10.0):
    end = time.monotonic() + t
    while not cond():
        if time.monotonic() > end:
            return False
        await asyncio.sleep(0.01)
    return True


async def test_runner_interface():
    port = free_port()
    m = MappingConfig.from_dict({
        "name": "gw", "kind": "net", "serial": {"port": "/dev/ser2net-test-missing"},
        "network": {"mode": "server", "protocol": "modbus", "bind_ip": "127.0.0.1",
                    "port": port}})
    m.validate()
    attempts: list[float] = []

    async def no_device(settings):
        attempts.append(time.monotonic())
        raise FileNotFoundError(2, "No such file or directory", settings.port)

    logs: list[str] = []
    trace_dir = tempfile.mkdtemp(prefix="s2n_mbtrace_", dir=TMP)
    real_open, serial_io.open_serial = serial_io.open_serial, no_device
    r = ModbusGatewayRunner(m, logger=logs.append, trace_dir=trace_dir)
    try:
        assert r.listener is None, "not running: no listener"
        await r.start()
        assert r.listener is not None and r.listener.sockets, "running: its listener"
        assert r.listener.sockets[0].getsockname()[1] == port

        # observe-only console: a write is refused
        assert await r.serial_write(b"\x01\x03\x00\x00\x00\x01", source="console") is False

        # monitors that leave get nothing more
        a, b = Mon(), Mon()
        r.add_monitor(a)
        r.add_monitor(b)
        r.add_traffic_monitor(a)
        r.add_traffic_monitor(b)
        r._feed_monitors(b"one")
        r._feed_traffic(0, b"t1")
        r.discard_monitor(a)
        r.discard_traffic_monitor(b)
        r.discard_monitor(Mon())  # one that never came: nothing happens
        r._feed_monitors(b"two")
        r._feed_traffic(1, b"t2")
        assert a.fed == [b"one"] and b.fed == [b"one", b"two"], (a.fed, b.fed)
        assert a.traffic == [(0, b"t1"), (1, b"t2")] and b.traffic == [(0, b"t1")]

        # the port is missing: tried, then a backoff (0.5 s, 1.1 s, then 2.2 s); a device
        # plugged in: tried at once, not at the end of the 2.2 s
        assert await until(lambda: len(attempts) >= 3, 15), attempts
        n = len(attempts)
        # (wake only ends a pause under way: wait until the link sleeps in its backoff)
        backoff = r._link._backoff
        assert await until(lambda: backoff._woken is not None, 5), "no backoff pause began"
        r.wake_serial()
        assert await until(lambda: len(attempts) > n, 3), "wake_serial did not try the port"
        assert attempts[n] - attempts[n - 1] < 1.8, (
            "tried at the end of the backoff, not when woken", attempts)

        # a timed capture: the trace opens, then closes; the listener stays
        listener = r.listener
        m.options.trace_until = time.time() + 600
        assert await r.retrace() is True
        assert r.tracer is not None and r.tracer.path == os.path.join(
            trace_dir, f"{m.id}-capture.log"), r.tracer.path
        assert await r.retrace() is False, "nothing to change"
        m.options.trace_until = 0.0
        assert await r.retrace() is True and r.tracer is None
        assert any(line.startswith("tracing to ") and line.endswith(" ended") for line in logs), logs
        assert r.listener is listener
    finally:
        await asyncio.wait_for(r.stop(), 15)
        serial_io.open_serial = real_open
        shutil.rmtree(trace_dir, ignore_errors=True)
    assert r.listener is None, "stopped: no listener"
    print("Modbus gateway runner: listener while running, observe-only console, monitors "
          "leave, wake_serial tries at once, retrace opens/closes the trace  OK")


def main():
    asyncio.run(test_runner_interface())
    print("\nPASS: Modbus gateway runner interface")


if __name__ == "__main__":
    main()
