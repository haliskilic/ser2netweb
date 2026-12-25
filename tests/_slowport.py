"""A stand-in serial port that takes data only as fast as a test lets it (serial_io.open_serial
patched to SlowPort.open): what was written waits in it as in a real port's transport, and
drain() holds the writer back above 64 KiB until 16 KiB are left. ``take(n)`` / ``pace(rate)``
let the device take bytes (``heard``), ``say(data)`` makes it speak, ``fail(exc)`` unplugs it
as Windows' transport does (the error reaches the waiting writer); settings and the BREAK
changes are in ``events`` with the bytes still waiting then. No PTY: runs on Windows too."""
import asyncio
import contextlib
from unittest import mock

from ser2netweb.engine import serial_io, serial_link
from ser2netweb.engine.bridge import MappingRunner

HIGH, LOW = 64 * 1024, 16 * 1024
SETTINGS = {"baudrate", "bytesize", "parity", "stopbits", "xonxoff", "rtscts", "dsrdtr"}


class Serial:
    def __init__(self, port):
        self.__dict__.update(baudrate=9600, bytesize=8, parity="N", stopbits=1,
                             xonxoff=False, rtscts=False, dsrdtr=False, rts=True, dtr=True,
                             break_condition=False, cts=False, dsr=False, ri=False, cd=False,
                             port=port, out_waiting=0)

    def __setattr__(self, name, value):
        if name in SETTINGS or name == "break_condition":
            self.port.events.append((name, value, len(self.port.waiting)))
        self.__dict__[name] = value

    def reset_input_buffer(self):
        pass

    def reset_output_buffer(self):
        pass


class _Writer:
    """The port's StreamWriter and transport in one."""

    def __init__(self, port):
        self.port, self.transport, self.serial = port, self, port.serial
        self.closed = asyncio.get_running_loop().create_future()
        self.room = asyncio.Event()
        self.room.set()

    def write(self, data):
        if not self.closed.done():
            self.port.waiting += data
            if len(self.port.waiting) > HIGH:
                self.room.clear()

    async def drain(self):
        await self.room.wait()
        if self.port.failed is not None:
            raise self.port.failed

    def get_write_buffer_size(self):
        return len(self.port.waiting)

    def is_closing(self):
        return self.closed.done()

    def abort(self):
        if not self.closed.done():
            self.closed.set_result(None)
            self.port.waiting.clear()
            self.room.set()

    close = abort

    async def wait_closed(self):
        await asyncio.shield(self.closed)


class SlowPort:
    def __init__(self):
        self.waiting = bytearray()  # written to the port, not taken by the device yet
        self.heard = bytearray()    # what the device took
        self.events = []            # (setting, value, bytes waiting then)
        self.failed = None
        self.opens = 0
        self.present = True
        self._pace = None

    async def open(self, settings):
        if not self.present:
            raise OSError(2, "could not open port: No such file or directory")
        self.opens += 1
        self.failed = None
        self.serial = Serial(self)
        self.serial.__dict__["baudrate"] = settings.baudrate
        self.reader, self.writer = asyncio.StreamReader(), _Writer(self)
        return self.reader, self.writer, self.serial, settings.port

    def say(self, data):
        self.reader.feed_data(data)

    def take(self, n):
        self.heard += self.waiting[:n]
        del self.waiting[:n]
        if len(self.waiting) <= LOW:
            self.writer.room.set()

    def pace(self, rate):
        """The device takes ``rate`` bytes a second from now on (0: nothing)."""
        if self._pace is not None:
            self._pace.cancel()
            self._pace = None

        async def run():
            loop = asyncio.get_running_loop()
            last = loop.time()
            while True:
                await asyncio.sleep(0.02)
                now = loop.time()
                self.take(int(rate * (now - last)))
                last = now

        if rate:
            self._pace = asyncio.ensure_future(run())

    def fail(self, exc):
        self.present, self.failed = False, exc
        self.waiting.clear()
        self.writer.closed.set_result(None)
        self.writer.room.set()
        self.reader.set_exception(exc)


@contextlib.asynccontextmanager
async def running(mapping, port, logs):
    """A started MappingRunner on ``port`` (stopped at the end)."""
    runner = MappingRunner(mapping, logger=logs.append)
    with mock.patch.object(serial_io, "open_serial", port.open), \
            mock.patch.object(serial_link.Backoff, "pause", lambda self: 0.05):
        await runner.start()
        try:
            yield runner
        finally:
            port.pace(0)
            await asyncio.wait_for(runner.stop(), 20)
