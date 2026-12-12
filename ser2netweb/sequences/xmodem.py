"""XMODEM and YMODEM senders on an engine Session (the device is the receiver: U-Boot's
loadx / loady, a modem, a bootloader's "rx").

Protocols (PROTOCOLS):
  xmodem     128-byte blocks; an 8-bit checksum or a CRC-16, as the receiver asks (it sends
             NAK for the checksum, "C" for the CRC);
  xmodem-1k  1024-byte blocks with a CRC-16 (128-byte ones for a short last block); a
             receiver that asks for the checksum gets 128-byte blocks;
  ymodem     batch: per file a block 0 with its name and size ("name\\0size mtime 0"),
             then its data as xmodem-1k, EOT (the receiver's NAK of the first EOT answered
             with a second one); an empty block 0 ends the batch.

Each block is sent again when the receiver answers NAK or nothing within BLOCK_TIMEOUT_S,
at most RETRIES times, then the transfer is cancelled. Two CANs from the receiver cancel
it; cancelling from here sends CAN CAN (CANCEL). The receiver must start (its first NAK or
"C") within START_TIMEOUT_S. The data is read from a Source as it goes (FileSource: a
file, in chunks, off the event loop).

An ACK carries no block number, so an answer that belongs to something else must never be
taken for the block just sent (the next blocks would be answered one late, and a NAK of
the last block taken for the EOT's would end the transfer "done" with a truncated file):
  - what came before a block was written is dropped (a purge before each send);
  - a block goes again only on a NAK or no answer; when one that went more than once is
    ACKed, the receiver may answer its other copy too (a checksum receiver's start NAK
    that crossed block 1 sent it twice; so did a timeout whose ACK came just after it):
    a moment (the block's line time, from the link's byte_s, and RESEND_SETTLE_S) lets
    that answer come, and it is dropped;
  - other bytes than the answer waited for (a "C" that crossed block 1, line noise) are
    skipped; at the end the data acknowledged must be the files' size.
(The line time is not used to refuse an answer that comes "too soon": a USB device's
virtual serial port ignores the baud rate and answers sooner than it.)

    result = await send(session, "ymodem", [FileSource(path, "u-boot.bin")], progress=cb)
"""
from __future__ import annotations

import asyncio
import binascii
import contextlib
import os
import time
from collections.abc import Callable
from typing import Any, Optional, Protocol

from .engine import Session, StepFailed

SOH, STX, EOT, ACK, NAK, CAN, SUB = 0x01, 0x02, 0x04, 0x06, 0x15, 0x18, 0x1A
CRC_C = 0x43  # "C"
CANCEL = bytes([CAN, CAN])
PROTOCOLS = ("xmodem", "xmodem-1k", "ymodem")
START_TIMEOUT_S = 60.0
BLOCK_TIMEOUT_S = 10.0
EOT_TIMEOUT_S = 10.0
RETRIES = 10
RESEND_SETTLE_S = 0.25   # after a block sent again is ACKed: its other copy's answer comes
READ_CHUNK = 64 * 1024
# the biggest file one transfer takes (an upload over it is refused)
FILE_MAX_BYTES = 64 * 1024 * 1024
NAME_MAX = 255


def crc16(data: bytes) -> int:
    """CRC-16/XMODEM (CCITT polynomial 0x1021, initial 0)."""
    return binascii.crc_hqx(data, 0)


def checksum(data: bytes) -> int:
    return sum(data) & 0xFF


class Source(Protocol):
    name: str
    size: int
    mtime: float

    async def read(self, n: int) -> bytes: ...


class BytesSource:
    """A file's content in memory."""

    def __init__(self, name: str, data: bytes, mtime: float = 0.0) -> None:
        self.name, self.data, self.size, self.mtime = name, data, len(data), mtime
        self._pos = 0

    async def read(self, n: int) -> bytes:
        out = self.data[self._pos:self._pos + n]
        self._pos += len(out)
        return out


class FileSource:
    """A file on disk, read in READ_CHUNK pieces in a worker thread."""

    def __init__(self, path: str, name: str = "") -> None:
        self.path = path
        self.name = name or os.path.basename(path)
        st = os.stat(path)
        self.size, self.mtime = st.st_size, st.st_mtime
        self._fh: Any = None
        self._buf = b""

    async def read(self, n: int) -> bytes:
        if self._fh is None:
            self._fh = await asyncio.to_thread(open, self.path, "rb")
        while len(self._buf) < n:
            more = await asyncio.to_thread(self._fh.read, READ_CHUNK)
            if not more:
                break
            self._buf += more
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    async def close(self) -> None:
        if self._fh is not None:
            await asyncio.to_thread(self._fh.close)
            self._fh = None


class _Receiver:
    """Bytes from the receiver: the session's inbox's raw bytes, one at a time."""

    def __init__(self, session: Session) -> None:
        self.s = session
        self.inbox = session.inbox
        self._ev = self.inbox.subscribe()

    def close(self) -> None:
        self.inbox.unsubscribe(self._ev)

    def purge(self) -> None:
        self.inbox.raw.clear()

    def cancelled(self) -> bool:
        """Two CANs in what came (the receiver cancels)."""
        return self.inbox.raw.count(CAN) >= 2

    def drop(self, values: tuple[int, ...]) -> int:
        """Remove those byte values from what came (the rest stays); how many went."""
        raw = self.inbox.raw
        kept = bytes(b for b in raw if b not in values)
        n = len(raw) - len(kept)
        if n:
            raw[:] = kept
        return n

    async def byte(self, timeout: float) -> Optional[int]:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            self.s.check()
            if self.inbox.raw:
                b = self.inbox.raw[0]
                del self.inbox.raw[0]
                return b
            if self.inbox.closed:
                raise StepFailed("mapping_stopped", self.inbox.closed)
            left = end - loop.time()
            if left <= 0:
                return None
            self._ev.clear()
            if self.inbox.raw:
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await self.s.race(self._ev.wait(), timeout=left)

    async def start_signal(self, timeout: float) -> int:
        """The receiver's start: NAK (checksum) or "C" (CRC). Text before it (a
        bootloader's "Ready for binary download ...") is skipped: the signal is a NAK or
        "C" with nothing after it."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            self.s.check()
            raw = self.inbox.raw
            if raw and raw[-1] in (NAK, CRC_C):
                sig = raw[-1]
                raw.clear()
                return sig
            if raw and CAN in raw and raw.count(CAN) >= 2:
                raise StepFailed("cancelled", "the receiver cancelled the transfer")
            raw.clear()
            if self.inbox.closed:
                raise StepFailed("mapping_stopped", self.inbox.closed)
            left = end - loop.time()
            if left <= 0:
                raise StepFailed("timeout", f"the receiver did not start within {timeout:g} s "
                                            "(no NAK or C): start it first (loadx, loady, rx, "
                                            "...)")
            self._ev.clear()
            if self.inbox.raw:
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await self.s.race(self._ev.wait(), timeout=left)


class Transfer:
    """One XMODEM / YMODEM send (module docstring). `progress(state)` is called after
    every block with self.status()."""

    def __init__(self, session: Session, protocol: str, files: list[Source], *,
                 progress: Optional[Callable[[dict[str, Any]], None]] = None,
                 start_timeout: float = START_TIMEOUT_S, block_timeout: float = BLOCK_TIMEOUT_S,
                 retries: int = RETRIES, byte_s: Optional[float] = None) -> None:
        if protocol not in PROTOCOLS:
            raise ValueError(f"protocol must be one of {', '.join(PROTOCOLS)}")
        if not files or (protocol != "ymodem" and len(files) != 1):
            raise ValueError("XMODEM sends one file, YMODEM one or more")
        self.s, self.protocol, self.files = session, protocol, files
        self.progress = progress
        self.start_timeout, self.block_timeout, self.retries = start_timeout, block_timeout, \
            retries
        self.crc = protocol != "xmodem"
        self.total = sum(f.size for f in files)
        self.sent = 0           # data bytes acknowledged
        self.blocks = 0
        self.retried = 0        # blocks sent again
        self.file_index = 0
        self.started = time.time()
        self.rx = _Receiver(session)
        # the time one byte takes on the line (the link's, when it knows: port.RunnerLink)
        self.byte_s = float(byte_s if byte_s is not None
                            else getattr(session.link, "byte_s", 0.0) or 0.0)
        self.stray = 0          # answers dropped as not belonging to what was just sent

    def status(self) -> dict[str, Any]:
        f = self.files[min(self.file_index, len(self.files) - 1)]
        return {"protocol": self.protocol, "crc": self.crc, "bytes": self.sent,
                "total": self.total, "blocks": self.blocks, "retries": self.retried,
                "file": f.name, "file_index": self.file_index, "files": len(self.files),
                "stray": self.stray, "elapsed_s": round(time.time() - self.started, 1)}

    def _note(self) -> None:
        if self.progress is not None:
            self.progress(self.status())

    async def cancel(self) -> None:
        """Tell the receiver the transfer ends (CAN CAN)."""
        with contextlib.suppress(Exception):
            await self.s.link.write(CANCEL)

    def _packet(self, seq: int, data: bytes, size: int, pad: int) -> bytes:
        data = data + bytes([pad]) * (size - len(data))
        head = bytes([STX if size == 1024 else SOH, seq & 0xFF, 0xFF - (seq & 0xFF)])
        tail = crc16(data).to_bytes(2, "big") if self.crc else bytes([checksum(data)])
        return head + data + tail

    async def _answer(self, timeout: float, wanted: tuple[int, ...] = (ACK, NAK)
                      ) -> Optional[int]:
        """The receiver's answer: the first of `wanted` within `timeout` (None: none came).
        Every other byte is skipped — a receiver's "C" that crossed the first block, line
        noise —, so a stray byte can't put the answers out of step with the blocks. Two
        CANs in a row: StepFailed("cancelled")."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        can = False
        while True:
            got = await self.rx.byte(max(0.0, end - loop.time()))
            if got is None:
                return None
            if got == CAN:
                if can:
                    raise StepFailed("cancelled", "the receiver cancelled the transfer")
                can = True
                continue
            can = False
            if got in wanted:
                return got

    def _stray(self, n: int) -> None:
        if n:
            self.stray += n
            self.s.transcript.add("note", f"{n} answer(s) to a block's other copy dropped")

    async def _send(self, data: bytes, timeout: float) -> Optional[int]:
        """Write `data` (a block, an EOT) and wait for its answer (_answer): what came
        before it was written is no answer to it."""
        self.rx.purge()
        await self.s.write(data)
        return await self._answer(timeout)

    async def _block(self, seq: int, data: bytes, size: int, pad: int = SUB) -> None:
        """Send one block until the receiver ACKs it: only a NAK or no answer within the
        timeout sends it again (_answer skips anything else). After a block that went more
        than once, the answer to its other copy is waited for and dropped."""
        pkt = self._packet(seq, data, size, pad)
        for attempt in range(self.retries + 1):
            if attempt:
                self.retried += 1
                self.s.transcript.add("note", f"block {seq} sent again ({attempt})")
            if await self._send(pkt, self.block_timeout) == ACK:
                self.blocks += 1
                if attempt:
                    await self.s.delay(len(pkt) * self.byte_s + RESEND_SETTLE_S)
                    if self.rx.cancelled():
                        raise StepFailed("cancelled", "the receiver cancelled the transfer")
                    self._stray(self.rx.drop((ACK, NAK)))
                return
        await self.cancel()
        raise StepFailed("transfer", f"block {seq} was not acknowledged after "
                                     f"{self.retries} retries")

    async def _eot(self, ymodem: bool) -> None:
        """The end of a file: EOT until the receiver ACKs it (a NAK of the first EOT is
        YMODEM's rule, and some XMODEM receivers' too)."""
        for _attempt in range(self.retries + 1):
            if await self._send(bytes([EOT]), EOT_TIMEOUT_S) == ACK:
                return
        await self.cancel()
        raise StepFailed("transfer", "the end of the file (EOT) was not acknowledged")

    async def _data(self, src: Source) -> None:
        big = self.protocol in ("xmodem-1k", "ymodem") and self.crc
        seq, left, acked = 1, src.size, 0
        while left > 0:
            size = 1024 if big and left > 128 else 128
            data = await src.read(min(size, left))
            if not data:
                raise StepFailed("transfer", f"{src.name}: the file ended early")
            await self._block(seq, data, size)
            seq += 1
            left -= len(data)
            acked += len(data)
            self.sent += len(data)
            self._note()
        if acked != src.size:
            await self.cancel()
            raise StepFailed("transfer", f"{src.name}: {acked} of {src.size} bytes were "
                                         "acknowledged")

    async def _expect_c(self) -> None:
        """YMODEM: the receiver asks for what comes next with "C" (an ACK it repeats, and
        anything else, is skipped)."""
        if await self._answer(self.block_timeout * (self.retries + 1), (CRC_C,)) == CRC_C:
            return
        await self.cancel()
        raise StepFailed("transfer", "the receiver did not ask for the next block (C)")

    @staticmethod
    def _header(src: Optional[Source]) -> bytes:
        if src is None:
            return b""
        name = os.path.basename(src.name.replace("\\", "/")).encode("utf-8", "replace")[:NAME_MAX]
        return name + b"\0" + f"{src.size} {int(src.mtime or 0):o} 0".encode()

    async def run(self) -> dict[str, Any]:
        """Send the files; the final status. Raises StepFailed (cancelled, timeout,
        transfer, mapping_stopped, stopped) — after CAN CAN to the receiver when it was
        under way."""
        s = self.s
        try:
            start = await self.rx.start_signal(self.start_timeout)
            s.transcript.add("note", f"receiver started ({'CRC-16' if start == CRC_C else 'checksum'})")
            if self.protocol == "ymodem":
                if start != CRC_C:
                    raise StepFailed("transfer", "the receiver asks for checksums: YMODEM needs "
                                                 "CRC-16 (use XMODEM)")
                for i, src in enumerate(self.files):
                    self.file_index = i
                    head = self._header(src)
                    await self._block(0, head, 128 if len(head) <= 128 else 1024, pad=0)
                    await self._expect_c()
                    await self._data(src)
                    await self._eot(True)
                    await self._expect_c()
                    s.transcript.add("note", f"{src.name}: {src.size} bytes sent")
                await self._block(0, b"", 128, pad=0)
            else:
                self.crc = start == CRC_C
                await self._data(self.files[0])
                await self._eot(False)
                s.transcript.add("note", f"{self.files[0].name}: {self.files[0].size} bytes sent")
            if self.sent != self.total:
                raise StepFailed("transfer", f"{self.sent} of {self.total} bytes were "
                                             "acknowledged")
            self.file_index = len(self.files) - 1
            self._note()
            return self.status()
        except StepFailed as e:
            if e.reason in ("stopped", "timeout") and self.blocks:
                await self.cancel()
            elif e.reason == "stopped":
                await self.cancel()
            raise
        finally:
            self.rx.close()


async def send(session: Session, protocol: str, files: list[Source], **kw: Any) -> dict[str, Any]:
    """Send `files` with `protocol` (Transfer); the final status."""
    return await Transfer(session, protocol, files, **kw).run()
