"""XMODEM / YMODEM sending (ser2netweb/sequences/xmodem.py) against a receiver written
here in pure Python, over an in-memory link (no serial port, no socket):

  * XMODEM with the checksum and with CRC-16 (as the receiver asks), XMODEM-1K (and its
    fallback to 128-byte checksum blocks), YMODEM with two files (names, sizes, contents);
  * a block corrupted on the way is NAKed by the receiver's CRC check and sent again; a
    lost answer is waited out and the block sent again; a block refused every time ends
    the transfer after the retries, with CANs to the receiver;
  * a stray "C" crossing the first block and a doubled ACK skipped: a corrupted middle or
    last block is still sent again, "done" only with the whole file;
  * a checksum receiver's start NAK crossing block 1, and an ACK that comes after the block
    timeout (the block already sent again): neither is taken for a later block's answer,
    with or without the link's line time (byte_s); "done" only with the whole file;
  * the receiver cancelling (CAN CAN), the sender cancelling (stop: a run of
    CANs; the receiver needs three, as U-Boot), a receiver
    that never starts (timeout), text before the receiver's "C" skipped;
  * a file read from disk (FileSource) in chunks.

Run: python3 tests/serial/test_console_xmodem.py
"""
from __future__ import annotations

import asyncio
import binascii
import os
import tempfile

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.sequences import engine, xmodem
from ser2netweb.sequences.engine import StepFailed

SOH, STX, EOT, ACK, NAK, CAN, SUB = 0x01, 0x02, 0x04, 0x06, 0x15, 0x18, 0x1A


class Receiver:
    """An XMODEM / YMODEM receiver: what the sender writes goes to on_bytes(); its answers
    go into the session's inbox (as a device's output)."""

    def __init__(self, inbox: engine.Inbox, *, crc: bool = True, ymodem: bool = False,
                 cancel_at: int | None = None, silent_once: set | None = None,
                 always_nak: set | None = None, start: bool = True, banner: bytes = b"",
                 cans: int = 3):
        self.cans = cans       # (CANs in a row that cancel it: U-Boot waits for three)
        self.inbox, self.crc, self.ymodem = inbox, crc, ymodem
        self.cancel_at = cancel_at
        self.silent_once = set(silent_once or ())
        self.always_nak = set(always_nak or ())
        self.buf = bytearray()
        self.files: list[tuple[str, int, bytes]] = []
        self.cur = bytearray()
        self.cur_name, self.cur_size = "", 0
        self.expect = 1
        self.started = False
        self.eots = 0
        self.naks = 0
        self.cancelled_by_sender = False
        self.done = False
        self.blocks = 0
        self.want_start = start
        self.banner = banner
        self._task = None

    def say(self, *b: int) -> None:
        asyncio.get_running_loop().call_soon(self.inbox.feed, bytes(b))

    async def run(self) -> None:
        if self.banner:
            self.inbox.feed(self.banner)
        while self.want_start and not self.started and not self.done:
            self.inbox.feed(b"C" if self.crc else bytes([NAK]))
            await asyncio.sleep(0.05)

    def begin(self) -> None:
        self._task = asyncio.ensure_future(self.run())

    def _finish_file(self) -> None:
        data = bytes(self.cur)
        if self.ymodem:
            data = data[:self.cur_size]
        self.files.append((self.cur_name, len(data), data))
        self.cur = bytearray()
        self.expect = 1

    def on_bytes(self, data: bytes) -> None:
        self.buf += data
        while self.buf:
            b = self.buf[0]
            if b == CAN:
                if len(self.buf) < self.cans and set(self.buf) == {CAN}:
                    return
                if self.buf[:self.cans] == bytes([CAN]) * self.cans:
                    self.cancelled_by_sender = True
                    self.done = True
                    self.buf.clear()
                    return
                del self.buf[0]
                continue
            if b == EOT:
                del self.buf[0]
                self.eots += 1
                if self.ymodem and self.eots % 2 == 1:
                    self.say(NAK)
                    continue
                self._finish_file()
                self.say(ACK)
                if self.ymodem:
                    self.say(ord("C"))
                else:
                    self.done = True
                continue
            if b not in (SOH, STX):
                del self.buf[0]
                continue
            size = 1024 if b == STX else 128
            need = 3 + size + (2 if self.crc else 1)
            if len(self.buf) < need:
                return
            pkt = bytes(self.buf[:need])
            del self.buf[:need]
            self.started = True
            seq, inv, data = pkt[1], pkt[2], pkt[3:3 + size]
            if self.crc:
                good = binascii.crc_hqx(data, 0) == int.from_bytes(pkt[-2:], "big")
            else:
                good = sum(data) & 0xFF == pkt[-1]
            if seq != 0xFF - inv or not good:
                self.naks += 1
                self.say(NAK)
                continue
            if seq in self.silent_once:
                self.silent_once.discard(seq)
                continue                       # (the answer is lost)
            if seq in self.always_nak:
                self.naks += 1
                self.say(NAK)
                continue
            if self.cancel_at is not None and self.blocks >= self.cancel_at:
                self.say(CAN, CAN)
                self.done = True
                return
            if self.ymodem and seq == 0 and self.expect == 1 and not self.cur:
                name, _, rest = data.partition(b"\0")
                if not name:
                    self.say(ACK)
                    self.done = True
                    return
                self.cur_name = name.decode()
                self.cur_size = int(rest.split(b" ")[0].rstrip(b"\0") or 0)
                self.say(ACK, ord("C"))
                continue
            if seq == self.expect & 0xFF:
                self.cur += data
                self.expect += 1
                self.blocks += 1
                self.say(ACK)
            elif seq == (self.expect - 1) & 0xFF:
                self.say(ACK)                  # (a block it has: sent again after a lost ACK)
            else:
                self.say(CAN, CAN)
                self.done = True
                return


class Wire:
    """engine.Link to the receiver; `corrupt`: block numbers whose first copy gets a byte
    flipped on the way."""

    def __init__(self, rx: Receiver, corrupt: set | None = None):
        self.rx = rx
        self.corrupt = set(corrupt or ())
        self.written = bytearray()

    async def write(self, data: bytes) -> None:
        self.written += data
        if data[:1] in (bytes([SOH]), bytes([STX])) and len(data) > 4 and data[1] in self.corrupt:
            self.corrupt.discard(data[1])
            data = data[:10] + bytes([data[10] ^ 0x55]) + data[11:]
        await asyncio.sleep(0)
        self.rx.on_bytes(data)

    async def send_break(self) -> None:
        pass


def setup(**kw):
    inbox = engine.Inbox()
    corrupt = kw.pop("corrupt", None)
    rx = Receiver(inbox, **kw)
    wire = Wire(rx, corrupt)
    session = engine.Session(wire, inbox)
    session.start()
    return rx, wire, session


def payload(n: int, seed: int = 7) -> bytes:
    return bytes((i * 31 + seed) & 0xFF for i in range(n))


async def _xmodem_crc_and_checksum():
    for crc in (True, False):
        rx, wire, s = setup(crc=crc)
        rx.begin()
        data = payload(1000)
        status = await xmodem.send(s, "xmodem", [xmodem.BytesSource("a.bin", data)],
                                   block_timeout=1)
        got = rx.files[0][2]
        assert got[:1000] == data and set(got[1000:]) <= {SUB}, (crc, len(got))
        assert len(got) == 1024 and status["crc"] is crc and status["blocks"] == 8, status
        await s.close()
    print("XMODEM: checksum and CRC-16 as the receiver asks, padded with SUB  OK")


async def _xmodem_1k():
    rx, wire, s = setup(crc=True)
    rx.begin()
    data = payload(3000)
    status = await xmodem.send(s, "xmodem-1k", [xmodem.BytesSource("b.bin", data)])
    got = rx.files[0][2]
    # 2 x 1024 + the rest (952 bytes) in 1024 too (more than 128 left): 3 blocks
    assert got[:3000] == data and status["blocks"] == 3, status
    assert wire.written.count(bytes([STX])) >= 3
    await s.close()
    # a receiver that asks for checksums gets 128-byte blocks
    rx, wire, s = setup(crc=False)
    rx.begin()
    status = await xmodem.send(s, "xmodem-1k", [xmodem.BytesSource("b.bin", data)])
    assert rx.files[0][2][:3000] == data and status["blocks"] == 24 and not status["crc"], status
    await s.close()
    print("XMODEM-1K: 1024-byte CRC blocks; 128-byte checksum blocks for a checksum receiver  OK")


async def _ymodem_batch():
    rx, wire, s = setup(crc=True, ymodem=True,
                        banner=b"## Ready for binary (ymodem) download to 0x82000000 at 115200 bps...\r\n")
    rx.begin()
    one, two = payload(2500, 1), payload(100, 2)
    status = await xmodem.send(s, "ymodem", [xmodem.BytesSource("u-boot.bin", one, 1700000000),
                                             xmodem.BytesSource("env.txt", two)])
    assert [(n, size) for n, size, _ in rx.files] == [("u-boot.bin", 2500), ("env.txt", 100)]
    assert rx.files[0][2] == one and rx.files[1][2] == two
    assert rx.done and status["bytes"] == 2600 and status["files"] == 2, status
    await s.close()
    print("YMODEM: a batch of two files with names and sizes, exact contents; text before "
          "the receiver's C skipped  OK")


async def _corrupted_and_lost_blocks():
    rx, wire, s = setup(crc=True, corrupt={2, 4}, silent_once={3})
    rx.begin()
    data = payload(128 * 6)
    status = await xmodem.send(s, "xmodem", [xmodem.BytesSource("c.bin", data)],
                               block_timeout=0.3)
    assert rx.files[0][2][:len(data)] == data, "contents after retries"
    assert rx.naks == 2 and status["retries"] == 3, (rx.naks, status)
    await s.close()
    # a block refused every time: after the retries the transfer fails, with CANs
    rx, wire, s = setup(crc=True, always_nak={2})
    rx.begin()
    try:
        await xmodem.send(s, "xmodem", [xmodem.BytesSource("d.bin", payload(600))],
                          retries=3, block_timeout=0.3)
        raise AssertionError("no failure")
    except StepFailed as e:
        assert e.reason == "transfer" and "block 2" in e.detail, e.detail
    assert wire.written.endswith(xmodem.CANCEL)
    await s.close()
    print("retries: a corrupted block (CRC) NAKed and sent again, a lost answer waited out; "
          "too many refusals end it with CANs  OK")


async def _cancel():
    # the receiver cancels after two blocks
    rx, wire, s = setup(crc=True, cancel_at=2)
    rx.begin()
    try:
        await xmodem.send(s, "xmodem", [xmodem.BytesSource("e.bin", payload(1000))])
        raise AssertionError("no failure")
    except StepFailed as e:
        assert e.reason == "cancelled", e.reason
    await s.close()
    # the sender cancels (the job is stopped): CANs go to the receiver
    rx, wire, s = setup(crc=True)
    rx.begin()
    slow = Slow(wire)
    s.link = slow
    task = asyncio.ensure_future(xmodem.send(s, "xmodem", [xmodem.BytesSource("f.bin",
                                                                            payload(20000))]))
    while rx.blocks < 3:
        await asyncio.sleep(0.01)
    s.stop("stopped", "stopped by a test")
    try:
        await task
        raise AssertionError("no failure")
    except StepFailed as e:
        assert e.reason == "stopped", e.reason
    await asyncio.sleep(0.05)
    assert rx.cancelled_by_sender and wire.written.endswith(xmodem.CANCEL)
    await s.close()
    print("cancel: the receiver's CAN CAN ends the transfer; a stopped job sends enough CANs  OK")


class Slow:
    """A link that takes its time per block (so a stop lands mid-transfer)."""

    def __init__(self, inner: Wire):
        self.inner = inner

    async def write(self, data: bytes) -> None:
        await asyncio.sleep(0.01)
        await self.inner.write(data)

    async def send_break(self) -> None:
        pass


async def _no_receiver():
    rx, wire, s = setup(start=False)
    try:
        await xmodem.send(s, "ymodem", [xmodem.BytesSource("g.bin", b"x")], start_timeout=0.3)
        raise AssertionError("no failure")
    except StepFailed as e:
        assert e.reason == "timeout" and "did not start" in e.detail, e.detail
    await s.close()
    # YMODEM needs CRC-16
    rx, wire, s = setup(crc=False, ymodem=True)
    rx.begin()
    try:
        await xmodem.send(s, "ymodem", [xmodem.BytesSource("h.bin", b"x")])
        raise AssertionError("no failure")
    except StepFailed as e:
        assert e.reason == "transfer" and "CRC-16" in e.detail, e.detail
    await s.close()
    print("a receiver that never starts: timeout; YMODEM refuses a checksum receiver  OK")


async def _file_source():
    folder = tempfile.mkdtemp(prefix="s2n-xmodem-")
    try:
        path = os.path.join(folder, "image.bin")
        data = payload(200 * 1024 + 77, 3)
        with open(path, "wb") as fh:
            fh.write(data)
        rx, wire, s = setup(crc=True, ymodem=True)
        rx.begin()
        src = xmodem.FileSource(path)
        status = await xmodem.send(s, "ymodem", [src])
        await src.close()
        assert rx.files[0] == ("image.bin", len(data), data), rx.files[0][:2]
        assert status["bytes"] == len(data) == status["total"], status
        await s.close()
    finally:
        for name in os.listdir(folder):
            os.remove(os.path.join(folder, name))
        os.rmdir(folder)
    print("a 200 KiB file read from disk in chunks, sent with YMODEM, arrives whole  OK")


BYTE_S = 10 / 115200


class LineWire:
    """A serial line at 115200 baud: write() returns at once (the port's buffer takes the
    bytes), the receiver gets them a line time later. `stray`: the receiver's periodic "C"
    (True) or those bytes cross the first block on the wire (`stray_after` seconds after it
    was written); `corrupt`: block numbers whose first copy is damaged on the way;
    `byte_s`: the line time of a byte the link tells the sender (port.RunnerLink does)."""

    def __init__(self, rx, corrupt=(), stray=False, stray_after=0.0, byte_s=None):
        self.rx, self.corrupt = rx, set(corrupt)
        self.stray = b"C" if stray is True else (stray or b"")
        self.stray_after = stray_after
        if byte_s is not None:
            self.byte_s = byte_s
        self.q: asyncio.Queue = asyncio.Queue()
        self.task = asyncio.ensure_future(self._deliver())
        self.first = True
        self.written = bytearray()

    async def _deliver(self):
        while True:
            data = await self.q.get()
            await asyncio.sleep(len(data) * BYTE_S)
            self.rx.on_bytes(data)

    async def write(self, data):
        self.written += data
        if self.first and data[:1] == bytes([SOH]):
            self.first = False
            if self.stray and self.stray_after:
                asyncio.get_running_loop().call_later(self.stray_after, self.rx.inbox.feed,
                                                      self.stray)
            elif self.stray:
                self.rx.inbox.feed(self.stray)
        if data[:1] in (bytes([SOH]), bytes([STX])) and len(data) > 4 and data[1] in self.corrupt:
            self.corrupt.discard(data[1])
            data = data[:10] + bytes([data[10] ^ 0x55]) + data[11:]
        self.q.put_nowait(data)

    async def send_break(self):
        pass


async def _stray_bytes():
    """A stray "C" after the first block (U-Boot repeats it until a block arrives) does not
    put the answers out of step: a block corrupted later — in the middle or the last one —
    is sent again on its NAK, and "done" means the receiver has the whole file."""
    for corrupt in (3, 6):
        for stray in (False, True):
            inbox = engine.Inbox()
            rx = Receiver(inbox, crc=True)
            wire = LineWire(rx, corrupt={corrupt}, stray=stray)
            s = engine.Session(wire, inbox)
            s.start()
            rx.begin()
            data = payload(128 * 6)
            status = await xmodem.send(s, "xmodem", [xmodem.BytesSource("a.bin", data)],
                                       block_timeout=1)
            await asyncio.sleep(0.05)
            assert rx.done and rx.files and rx.files[0][2][:len(data)] == data, \
                (corrupt, stray, rx.files)
            assert status["blocks"] == 6 and status["retries"] == 1, (corrupt, stray, status)
            wire.task.cancel()
            await s.close()
    # an ACK the receiver sends twice for a block is not taken for the next block's
    inbox = engine.Inbox()
    rx = DoubleAck(inbox, crc=True)
    wire = Wire(rx, corrupt={3})
    s = engine.Session(wire, inbox)
    s.start()
    rx.begin()
    data = payload(128 * 5)
    status = await xmodem.send(s, "xmodem", [xmodem.BytesSource("b.bin", data)],
                               block_timeout=1)
    assert rx.files[0][2][:len(data)] == data and status["retries"] == 1, status
    await s.close()
    print("stray bytes: a C crossing the first block, a doubled ACK; a corrupted middle or "
          "last block sent again on its NAK, done only with the whole file received  OK")


class SlowAck(Receiver):
    """ACKs block 2 later than the sender's block timeout (a slow flash write): 1.1 s for
    the test's 1 s, well clear of a timer's granularity (Windows: about 16 ms) on both
    sides — after the block was sent again, before the wait for its other answer ends."""
    LATE_S = 1.1

    def say(self, *b):
        if b == (ACK,) and self.blocks == 2 and not getattr(self, "_slow", False):
            self._slow = True
            asyncio.get_running_loop().call_later(self.LATE_S, self.inbox.feed, bytes(b))
            return
        super().say(*b)


async def _stray_nak_and_late_ack():
    """A checksum receiver's start NAK that crossed block 1 (it repeats NAK until a block
    comes) and an ACK later than the block timeout (block 2 already sent again) are not
    taken for a later block's answer: a corrupted last block is sent again on its NAK
    (not taken for the EOT's), and "done" means the receiver has the whole file. The
    answer to a resent block's other copy is waited for and dropped (with the link's line
    time, byte_s, or without it)."""
    data = payload(128 * 6)
    for byte_s in (None, BYTE_S):
        for crc, stray, corrupt, cls in ((False, bytes([NAK]), 6, Receiver),
                                         (False, bytes([NAK]), 3, Receiver),
                                         (True, b"", 6, SlowAck)):
            inbox = engine.Inbox()
            rx = cls(inbox, crc=crc)
            wire = LineWire(rx, corrupt={corrupt}, stray=stray, stray_after=0.002,
                            byte_s=byte_s)
            s = engine.Session(wire, inbox)
            s.start()
            rx.begin()
            case = (byte_s, crc, stray, corrupt, cls.__name__)
            status = await xmodem.send(s, "xmodem", [xmodem.BytesSource("a.bin", data)],
                                       block_timeout=1)
            await asyncio.sleep(0.3)
            assert rx.done and not rx.cancelled_by_sender, case
            assert rx.files and rx.files[0][2][:len(data)] == data, (case, rx.files)
            assert status["blocks"] == 6 and status["bytes"] == len(data), (case, status)
            # (how many blocks went again and which answers were dropped depends on when
            # the stray byte landed, which a coarse timer moves: not asserted)
            wire.task.cancel()
            await s.close()
    print("a checksum receiver's start NAK crossing block 1 and an ACK after the block "
          "timeout: not taken for a later block's answer (with and without the line time); "
          "a corrupted last block sent again, done only with the whole file  OK")


class DoubleAck(Receiver):
    """A receiver that ACKs block 2 twice."""

    def say(self, *b):
        if b == (ACK,) and self.blocks == 2 and not getattr(self, "_doubled", False):
            self._doubled = True
            b = (ACK, ACK)
        super().say(*b)


def test_crc16():
    # the CRC-16/XMODEM check value
    assert xmodem.crc16(b"123456789") == 0x31C3
    assert xmodem.checksum(b"\xff\x02") == 0x01
    print("CRC-16/XMODEM check value 0x31C3, 8-bit checksum  OK")


def test_all():
    test_crc16()
    for case in (_xmodem_crc_and_checksum, _xmodem_1k, _ymodem_batch,
                 _corrupted_and_lost_blocks, _cancel, _no_receiver, _file_source,
                 _stray_bytes, _stray_nak_and_late_ack):
        asyncio.run(asyncio.wait_for(case(), 60))


if __name__ == "__main__":
    test_all()
    print("\nPASS: XMODEM / YMODEM sending")
