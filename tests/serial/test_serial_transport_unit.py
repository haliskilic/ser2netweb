"""The serial transport's edges: the built-in copy of pyserial-asyncio-fast's transport, the
POSIX port class, the Windows port class and the opening of a stream
(ser2netweb/engine/serial_transport.py, serial_compat.py).

serial_transport.SerialTransport is what a distribution's package runs on (one without
pyserial-asyncio-fast); here it is driven directly with a stand-in port over a socket
pair, its Windows branch loaded as Windows loads it (os.name "nt"). Checked:
  * the transport's accessors (loop, serial, extra info, protocol), no write_eof;
  * reading: data to the protocol, paused and resumed; a port that fails while read
    is closed with that error;
  * writing: partial writes kept and sent in order, the write-buffer limits (pause /
    resume of the protocol, a protocol whose pause / resume raises goes to the loop's
    exception handler), flush() drops what waits, writes while closing are ignored, a
    port that fails while written (SerialException or anything else) is aborted and the
    loop told; limits that make no sense are refused;
  * close: flushes the port first (a failing flush is no failure), then connection_lost;
  * the Windows branch's polls: a port that fails while polled is aborted, a poll with
    room writes what waits;
  * PosixSerial on a PTY: closed ports refuse reads and writes, a read with nothing
    waiting is empty, the other side gone fails reads and writes with SerialException,
    a TIOCEXCL the driver refuses closes the port again; the custom-rate helpers;
  * OverlappedWrites when Windows can't make an event; WindowsSerial (on a stand-in
    pyserial Windows class and serial.win32): writes tracked, out_waiting the larger of
    the driver's queue and the writes in flight, flush() waits for them, cancel and close
    cancel them before the handle goes; the class chosen by SER2NETWEB_WINDOWS_SERIAL;
  * serial_compat.Transport stops watching for writability with nothing to write;
    open_stream closes a port whose open was cancelled once it opens, and one whose
    transport could not be built.

Run: python3 tests/serial/test_serial_transport_unit.py   (PTY parts: POSIX)
"""
import asyncio
import contextlib
import errno
import importlib.util
import logging
import os
import socket
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests import _server  # noqa: F401  (puts the checkout and ./lib on sys.path)

import serial

from _fake_win32 import FakeWin32
from ser2netweb.engine import serial_compat, serial_transport


class StandInPort:
    """What the transport uses of a pyserial port, over one end of a socket pair."""

    def __init__(self, sock):
        self.sock = sock
        sock.setblocking(False)
        self.timeout = self.write_timeout = None
        self.fail_read = None
        self.fail_write = None
        self.fail_poll = None
        self.fail_flush = None
        self.take = None  # bytes a write takes at most (None: all)
        self.closed = False
        self.flushed = False
        self.written = bytearray()

    def fileno(self):
        return self.sock.fileno()

    def read(self, size):
        if self.fail_read is not None:
            raise self.fail_read
        try:
            return self.sock.recv(size)
        except BlockingIOError:
            return b""

    def write(self, data):
        if self.fail_write is not None:
            raise self.fail_write
        data = bytes(data)
        if self.take is not None:
            if self.take == 0:
                raise BlockingIOError(errno.EAGAIN, "no room")
            data = data[:self.take]
        self.written += data
        return len(data)

    @property
    def in_waiting(self):
        if self.fail_poll is not None:
            raise self.fail_poll
        return 1

    @property
    def out_waiting(self):
        if self.fail_poll is not None:
            raise self.fail_poll
        return 0

    def flush(self):
        if self.fail_flush is not None:
            raise self.fail_flush
        self.flushed = True

    def close(self):
        self.closed = True


class Proto(asyncio.Protocol):
    def __init__(self, fail_pause=False, fail_resume=False):
        self.data = bytearray()
        self.made = None
        self.lost = asyncio.get_running_loop().create_future()
        self.paused = 0
        self.resumed = 0
        self.fail_pause, self.fail_resume = fail_pause, fail_resume

    def connection_made(self, transport):
        self.made = transport

    def data_received(self, data):
        self.data += data

    def connection_lost(self, exc):
        if not self.lost.done():
            self.lost.set_result(exc)

    def pause_writing(self):
        self.paused += 1
        if self.fail_pause:
            raise RuntimeError("pause failed")

    def resume_writing(self):
        self.resumed += 1
        if self.fail_resume:
            raise RuntimeError("resume failed")


async def until(check, timeout=5.0):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def transport_on_pair(cls=None, **proto_kw):
    loop = asyncio.get_running_loop()
    handled = []
    loop.set_exception_handler(lambda _loop, ctx: handled.append(ctx))
    ours, theirs = socket.socketpair()
    port = StandInPort(ours)
    proto = Proto(**proto_kw)
    t = (cls or serial_transport.SerialTransport)(loop, proto, port)
    await until(lambda: proto.made is t)
    try:
        yield t, proto, port, theirs, handled
    finally:
        if not t.is_closing():
            t.abort()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(proto.lost), 2)
        ours.close()
        theirs.close()
        loop.set_exception_handler(None)


async def _copy_basics_and_reads():
    async with transport_on_pair() as (t, proto, port, theirs, _handled):
        loop = asyncio.get_running_loop()
        assert t.loop is loop and t.serial is port
        assert t.get_extra_info("serial") is port and t.get_extra_info("socket", 7) == 7
        assert repr(t).startswith("SerialTransport(") and "StandInPort" in repr(t)
        assert t.can_write_eof() is False and t.get_protocol() is proto
        try:
            t.write_eof()
        except NotImplementedError:
            pass
        else:
            raise AssertionError("a serial transport has no end of file")
        other = Proto()
        t.set_protocol(other)
        assert t.get_protocol() is other
        t.set_protocol(proto)
        assert port.timeout == 0 and port.write_timeout == 0, "non-blocking port"
        if os.name == "posix":  # (the Windows branch polls in_waiting, which never pauses)
            t.pause_reading()
            theirs.sendall(b"held")
            await asyncio.sleep(0.1)
            assert proto.data == b"", "paused: nothing is delivered"
            t.resume_reading()
            await until(lambda: proto.data == b"held")
            port.fail_read = serial.SerialException("device reports readiness to read but "
                                                    "returned no data")
            theirs.sendall(b"x")
            exc = await asyncio.wait_for(proto.lost, 5)
            assert exc is port.fail_read, exc
            assert port.closed, "a port that fails while read is closed"


def test_copy_basics_and_reads():
    asyncio.run(_copy_basics_and_reads())
    print("built-in transport: accessors, no write_eof, reading paused / resumed, a read "
          "failure closes it with that error  OK")


async def _copy_writes_and_limits():
    async with transport_on_pair(fail_pause=True, fail_resume=True) as (t, proto, port, _o,
                                                                          handled):
        t.set_write_buffer_limits(high=4, low=2)
        port.take = 0  # the port takes nothing now
        t.write(b"abcdef")
        t.write(b"gh")
        assert t.get_write_buffer_size() == 8 and proto.paused == 1
        assert [c["message"] for c in handled] == ["protocol.pause_writing() failed"], handled
        port.take = None  # the device takes everything again: both writes go out joined
        t._write_ready()
        assert bytes(port.written) == b"abcdefgh" and t.get_write_buffer_size() == 0
        assert proto.resumed == 1 and handled[-1]["message"] == "protocol.resume_writing() failed"
        # flush(): what waits is dropped, the protocol may write again
        port.take = 0
        t.write(b"0123456789")
        assert proto.paused == 2
        t.flush()
        assert t.get_write_buffer_size() == 0 and proto.resumed == 2
        try:
            t.set_write_buffer_limits(high=1, low=2)
        except ValueError as e:
            assert "must be >=" in str(e), e
        else:
            raise AssertionError("high below low must be refused")
        port.take = 2  # partial writes: the rest waits and goes in order
        t.write(b"wxyz")
        assert bytes(port.written).endswith(b"wx") and t.get_write_buffer_size() == 2
        if os.name != "posix":
            # (upstream's Windows poll stops writing once the transport closes, so a close
            # with data waiting never completes: serial_compat.Transport's fix; here the
            # data goes out first)
            port.take = None
            await until(lambda: t.get_write_buffer_size() == 0)
        t.close()
        assert t.is_closing()
        t.write(b"ignored")
        if os.name == "posix":
            assert t.get_write_buffer_size() == 2, "writes while closing are ignored"
            port.take = None
            t._write_ready()  # the port is writable again: the close completes after it
        await asyncio.wait_for(asyncio.shield(proto.lost), 5)
        assert bytes(port.written).endswith(b"wxyz"), "a graceful close writes what waits"
        assert b"ignored" not in port.written, "writes while closing are ignored"
        assert port.flushed and port.closed


def test_copy_writes_and_limits():
    asyncio.run(_copy_writes_and_limits())
    print("built-in transport: partial writes in order, pause / resume at the limits (a "
          "protocol that raises goes to the loop's handler), flush(), bad limits, graceful "
          "close  OK")


async def _copy_write_failures():
    for error, message in ((serial.SerialException("write failed: EIO"),
                            "Fatal write error on serial transport"),
                           (RuntimeError("driver bug"),
                            "Unhandled fatal write error on serial transport")):
        async with transport_on_pair() as (t, proto, port, _o, handled):
            port.fail_write = error
            t.write(b"data")
            exc = await asyncio.wait_for(asyncio.shield(proto.lost), 5)
            assert exc is error, exc
            assert [c["message"] for c in handled] == [message], handled
            assert port.closed and not port.flushed, "aborted: no flush"
    # a graceful close whose flush fails: closed all the same (a debug line)
    async with transport_on_pair() as (t, proto, port, _o, _handled):
        port.fail_flush = serial.SerialException("flush failed")
        with mock.patch.object(serial_transport._LOGGER, "debug") as debug:
            t.close()
            assert await asyncio.wait_for(asyncio.shield(proto.lost), 5) is None
        assert port.closed and debug.call_args[0][0] == "Failed to flush serial connection"


def test_copy_write_failures():
    asyncio.run(_copy_write_failures())
    print("built-in transport: a write failure aborts it and tells the loop; a failing flush "
          "at close is no failure  OK")


def _load_as_windows(path, name):
    """``path`` (a module of ser2netweb.engine) loaded as Windows loads it."""
    spec = importlib.util.spec_from_file_location(f"ser2netweb.engine.{name}", path)
    module = importlib.util.module_from_spec(spec)
    real = os.name
    os.name = "nt"
    try:
        spec.loader.exec_module(module)
    finally:
        os.name = real
    return module


async def _copy_windows_polls():
    nt = _load_as_windows(serial_transport.__file__, "_s2n_test_transport_nt")
    assert hasattr(nt.SerialTransport, "_poll_read"), "not the Windows branch"
    async with transport_on_pair(cls=nt.SerialTransport) as (t, proto, port, _o, handled):
        await until(lambda: t._has_reader)
        port.take = 0
        t.write(b"queued")
        assert t._has_writer, "a write that waits is polled for"
        port.take = None
        await until(lambda: bytes(port.written) == b"queued")
        assert t.get_write_buffer_size() == 0
        port.fail_poll = serial.SerialException("ClearCommError failed")
        exc = await asyncio.wait_for(asyncio.shield(proto.lost), 5)
        assert exc is port.fail_poll, exc
        # (upstream's write poll also goes on with an empty buffer and trips its own assert:
        # the bug serial_compat.Transport fixes, tests/serial/test_serial_compat.py)
        fatal = [c for c in handled if c["message"] == "Fatal write error on serial transport"]
        assert len(fatal) == 1 and fatal[0]["exception"] is port.fail_poll, handled
        assert not t._has_reader and not t._has_writer, "not polled any more"


def test_copy_windows_polls():
    asyncio.run(_copy_windows_polls())
    print("built-in transport, Windows branch: a waiting write is polled out, a port that "
          "fails while polled is aborted  OK")


# --------------------------------------------------------------------------- PosixSerial
def test_posix_serial_on_a_pty():
    if os.name != "posix":
        print("SKIP: PosixSerial is the POSIX port class (PTYs)")
        return
    master, slave = os.openpty()
    name = os.ttyname(slave)
    os.close(slave)
    port = serial_compat.PosixSerial(None, timeout=0, write_timeout=0)
    port.port = name
    for call in (lambda: port.read(1), lambda: port.write(b"x")):
        try:
            call()
        except serial.PortNotOpenError:
            pass
        else:
            raise AssertionError("a closed port must refuse reads and writes")
    port.open()
    try:
        assert port.read(16) == b"", "nothing waiting: empty, at once"
        assert port.write(b"") == 0
        # a driver that answers EAGAIN (a PTY answers 0 bytes) and one that fails the read
        # (EIO from a USB adapter pulled out): the descriptor stands in for such a device
        tty_fd = port.fd
        r, w = os.pipe()
        os.set_blocking(r, False)
        try:
            port.fd = r
            assert port.read(16) == b"", "EAGAIN: nothing to read now"
            port.fd = w  # (reading a pipe's write end fails: EBADF)
            try:
                port.read(16)
            except serial.SerialException as e:
                assert str(e).startswith("read failed: "), e
            else:
                raise AssertionError("a failed read must raise SerialException")
        finally:
            port.fd = tty_fd
            os.close(r)
            os.close(w)
        os.close(master)
        master = None
        for call, what in ((lambda: port.read(16), "read"), (lambda: port.write(b"x"), "write")):
            try:
                call()
            except serial.SerialException as e:
                assert what in str(e) or "disconnected" in str(e), e
            else:
                raise AssertionError(f"a {what} with the other side gone must fail")
    finally:
        port.close()
        if master is not None:
            os.close(master)
    print("PosixSerial: closed ports refuse I/O, empty reads, the other side gone fails reads "
          "and writes  OK")


def test_tiocexcl_refused():
    if os.name != "posix":
        print("SKIP: TIOCEXCL is POSIX's")
        return
    master, slave = os.openpty()
    name = os.ttyname(slave)
    os.close(slave)
    real_ioctl = serial_compat.fcntl.ioctl

    def refuse(fd, request, *args):
        if request == serial_compat.termios.TIOCEXCL:
            raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")
        return real_ioctl(fd, request, *args)

    port = serial_compat.PosixSerial(None, timeout=0, write_timeout=0)
    port.port = name
    port.tiocexcl = True
    try:
        with mock.patch.object(serial_compat.fcntl, "ioctl", refuse):
            try:
                port.open()
            except serial.SerialException as e:
                assert "could not keep other programs out of" in str(e), e
                assert e.errno == errno.ENOTTY, e.errno
            else:
                raise AssertionError("a refused TIOCEXCL must fail the open")
        assert not port.is_open and port.fd is None, "the port is closed again"
    finally:
        port.close()
        os.close(master)
    print("TIOCEXCL refused by the driver: the open fails, the port is closed again  OK")


def test_custom_rate_helpers():
    if os.name != "posix" or sys.platform == "win32":
        print("SKIP: custom (termios) rates are POSIX's; the helpers exist only there")
        return
    assert serial_compat._needs_placeholder(SimpleNamespace(), "fast") is False
    posix = serial_compat.serialposix
    if hasattr(posix, "BOTHER"):
        assert serial_compat._needs_placeholder(SimpleNamespace(), 250000) is True
        saved = posix.BOTHER
        del posix.BOTHER  # a platform without it (macOS, the BSDs)
        try:
            assert serial_compat._needs_placeholder(SimpleNamespace(), 250000) is False
        finally:
            posix.BOTHER = saved
    if hasattr(posix, "TCGETS2"):
        r, w = os.pipe()
        try:
            serial_compat._input_speed_too(SimpleNamespace(fd=r), 250000)
        except ValueError as e:
            assert str(e).startswith("Failed to set custom baud rate (250000): "), e
        else:
            raise AssertionError("a descriptor that is no tty can't take a rate")
        finally:
            os.close(r)
            os.close(w)
    print("custom rates: a rate that is no number, a platform without BOTHER, a descriptor "
          "that is no tty  OK")


# --------------------------------------------------------------------------- Windows classes
def test_overlapped_writes_without_an_event():
    class NoEvent(FakeWin32):
        def CreateEvent(self, *a):
            self._last_error = 1450  # ERROR_NO_SYSTEM_RESOURCES
            return 0

    w = serial_compat.OverlappedWrites(NoEvent(), 7)
    try:
        w.write(b"abc")
    except serial.SerialException as e:
        assert str(e).startswith("CreateEvent failed ("), e
    else:
        raise AssertionError("a write without an event must fail")
    assert w.pending() == 0
    print("OverlappedWrites: no event to be had -> SerialException, nothing in flight  OK")


class StubWinSerial:
    """pyserial's serialwin32.Serial as far as WindowsSerial uses it."""

    def __init__(self, port=None, **kwargs):
        self.is_open = False
        self._port_handle = None
        self.write_timeout = kwargs.get("write_timeout")
        self.queued = 0  # the driver's own output queue
        self.cancels = 0
        self.handle_closed = 0
        if port is not None:
            self.port = port
            self.open()

    def open(self):
        self._port_handle = 77
        self.is_open = True

    @property
    def out_waiting(self):
        return self.queued

    def cancel_write(self):
        self.cancels += 1

    def _close(self):
        self.handle_closed += 1
        self._port_handle = None
        self.is_open = False

    def close(self):
        self._close()


def _windows_compat(win32):
    """serial_compat loaded as on Windows, on a stand-in serialwin32 and serial.win32."""
    serialwin32 = ModuleType("serial.serialwin32")
    serialwin32.Serial = StubWinSerial
    win32_module = ModuleType("serial.win32")
    for name in dir(win32):
        if not name.startswith("__"):
            setattr(win32_module, name, getattr(win32, name))
    real_platform = sys.platform
    # (as modules and as the package's attributes: on Windows pyserial imported its own)
    with mock.patch.dict(sys.modules, {"serial.serialwin32": serialwin32,
                                       "serial.win32": win32_module}), \
            mock.patch.object(serial, "serialwin32", serialwin32, create=True), \
            mock.patch.object(serial, "win32", win32_module, create=True):
        sys.platform = "win32"
        try:
            return _load_as_windows(serial_compat.__file__, "_s2n_test_compat_win")
        finally:
            sys.platform = real_platform


def test_windows_serial_class():
    win32 = FakeWin32()
    compat = _windows_compat(win32)
    real_name, real_platform = os.name, sys.platform
    os.name, sys.platform = "nt", "win32"
    try:
        assert compat.serial_class() is compat.WindowsSerial
        with mock.patch.dict(os.environ, {compat.WINDOWS_SERIAL_ENV: "pyserial"}):
            assert compat.serial_class() is serial.Serial, "pyserial's own on request"
    finally:
        os.name, sys.platform = real_name, real_platform
    port = compat.WindowsSerial(write_timeout=0)
    try:
        port.write(b"x")
    except serial.PortNotOpenError:
        pass
    else:
        raise AssertionError("a closed port must refuse a write")
    port.open()
    assert port.write(b"") == 0 and not win32.writes
    assert port.write(bytearray(b"abc")) == 3 and port.out_waiting == 3, "the write in flight"
    port.queued = 10
    assert port.out_waiting == 10, "the driver's queue when it is longer"
    port.queued = 0
    timer = threading.Timer(0.15, win32.complete, (3,))
    t0 = time.monotonic()
    timer.start()
    port.flush()
    assert time.monotonic() - t0 >= 0.1 and port.out_waiting == 0, "flush waits for the writes"
    port.write(b"defg")
    port.cancel_write()
    assert port.cancels == 1 and port.out_waiting == 0 and not win32.pending(), \
        "cancel_write cancels the writes in flight (and pyserial's)"
    port.write_timeout = 1
    try:
        port.write(b"x")
    except serial.SerialException as e:
        assert "non-blocking only" in str(e), e
    else:
        raise AssertionError("a write timeout other than 0 must be refused")
    port.write_timeout = 0
    port.write(b"hij")
    writes = port._writes
    port.close()
    assert port.handle_closed == 1 and port._writes is None and not win32.pending(), \
        "the writes are cancelled before the handle goes"
    assert writes.pending() == 0
    assert port.out_waiting == 0, "closed: the driver's queue only"
    print("WindowsSerial: writes tracked, out_waiting the larger of queue and writes in "
          "flight, flush waits, cancel / close cancel them first; the class by "
          "SER2NETWEB_WINDOWS_SERIAL  OK")


async def _windows_transport_idle_polls():
    compat = _windows_compat(FakeWin32())
    t = compat.Transport.__new__(compat.Transport)
    t._has_reader = False
    t._has_writer = False
    t._closing = False
    t._loop = asyncio.get_running_loop()
    t._poll_read()   # no reader (paused): no poll is scheduled
    t._poll_write()  # nothing to write: no poll either
    assert t._has_reader is False and t._has_writer is False
    t._has_reader = True
    t._closing = True
    t._poll_read()
    assert t._has_reader is True, "closing: the read poll is not scheduled again"


def test_windows_transport_idle_polls():
    asyncio.run(_windows_transport_idle_polls())
    print("Windows transport: a poll with no reader / writer (or closing) schedules none  OK")


# --------------------------------------------------------------------------- serial_compat
async def _write_ready_with_nothing_to_write():
    if os.name != "posix":
        return
    async with transport_on_pair(cls=serial_compat.Transport) as (t, _proto, _port, _o, _h):
        t._ensure_writer()
        assert t._has_writer
        t._write_ready()  # upstream asserted here (an empty buffer)
        assert not t._has_writer, "nothing to write: writability is not watched any more"


def test_write_ready_with_nothing_to_write():
    asyncio.run(_write_ready_with_nothing_to_write())
    print("Transport: a writable event with nothing to write stops the watch  OK")


class FakeOpened:
    def __init__(self):
        self.closed = threading.Event()
        self.timeout = self.write_timeout = None

    def close(self):
        self.closed.set()


async def _open_stream_cleanups():
    gate = threading.Event()
    opened = FakeOpened()

    def slow_open(device, rts, dtr, keep_out, **kwargs):
        gate.wait(5)
        return opened

    with mock.patch.object(serial_compat, "_open_port", slow_open):
        task = asyncio.ensure_future(serial_compat.open_stream("/dev/ttyS2N", 1024))
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert not opened.closed.is_set(), "still opening"
        gate.set()
        await until(opened.closed.is_set)  # closed once its open ended
    failing = FakeOpened()

    class Broken:
        def __init__(self, *a):
            raise RuntimeError("transport refused the port")

    with mock.patch.object(serial_compat, "_open_port", lambda *a, **k: failing), \
            mock.patch.object(serial_compat, "transport_class", lambda: Broken):
        try:
            await serial_compat.open_stream("/dev/ttyS2N", 1024)
        except RuntimeError as e:
            assert "transport refused" in str(e)
        else:
            raise AssertionError("a transport that can't be built must be raised")
    assert failing.closed.is_set(), "the port it was built on is closed"


async def _close_opened_on_failure():
    loop = asyncio.get_running_loop()
    failed = loop.create_future()
    failed.set_exception(OSError(errno.ENOENT, "no such port"))
    serial_compat._close_opened(failed)  # nothing to close, no error
    failed.exception()
    cancelled = loop.create_future()
    cancelled.cancel()
    serial_compat._close_opened(cancelled)
    broken = loop.create_future()
    broken.set_result(SimpleNamespace(close=mock.Mock(side_effect=OSError("gone"))))
    serial_compat._close_opened(broken)  # a close that fails is no error either
    assert broken.result().close.called


def test_open_stream_cleanups():
    async def both():
        await _open_stream_cleanups()
        await _close_opened_on_failure()
    asyncio.run(both())
    print("open_stream: a cancelled open closes the port once it opens, a transport that "
          "can't be built closes it; a failed or cancelled open has nothing to close  OK")


def main():
    logging.getLogger("ser2netweb").setLevel(logging.WARNING)
    test_copy_basics_and_reads()
    test_copy_writes_and_limits()
    test_copy_write_failures()
    test_copy_windows_polls()
    test_posix_serial_on_a_pty()
    test_tiocexcl_refused()
    test_custom_rate_helpers()
    test_overlapped_writes_without_an_event()
    test_windows_serial_class()
    test_windows_transport_idle_polls()
    test_write_ready_with_nothing_to_write()
    test_open_stream_cleanups()
    print("\nPASS: serial transport edges (built-in copy, port classes, open_stream)")


if __name__ == "__main__":
    main()
