"""XMODEM / YMODEM framing (ser2netweb/sequences/xmodem.py) under seeded fuzz, and the
failures tests/serial/test_console_xmodem.py doesn't reach, against its pure-Python receiver:

  * fuzz: random protocols, receiver modes (CRC-16 / checksum), file sizes (0, block
    bounds, random), names (paths, non-ASCII, over NAME_MAX) and corrupted blocks; what
    the sender wrote is parsed here on its own: every block's header, complement, size
    (1024 only while more than 128 bytes are left), padding (SUB; 0 in block 0) and CRC
    or checksum, block numbers wrapping after 255, YMODEM's block 0 (name, size, octal
    mtime) per file and the empty one that ends the batch, the EOTs; the receiver gets
    each file whole;
  * the constructor's refusals (protocol, file count) and the block 0 header;
  * failures: an EOT never acknowledged (CAN CAN), a YMODEM receiver that does not ask
    for the data ("C"), a file that ended early, the receiver cancelling during the
    pause after a block that went twice, CAN CAN instead of a start, the mapping stopping
    before the start and in the middle, a job stopped before any block (CAN CAN);
  * FileSource read in several chunks, an empty file.

Run: python3 tests/serial/test_console_xmodem_frames.py
"""
from __future__ import annotations

import asyncio
import binascii
import os
import random
import shutil
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)
from tests.serial.test_console_xmodem import Receiver, Wire, payload, setup

from ser2netweb.sequences import engine, xmodem
from ser2netweb.sequences.engine import StepFailed
from ser2netweb.sequences.xmodem import ACK, CAN, EOT, NAK, SOH, STX, SUB

SEED = int(os.environ.get("SER2NETWEB_FUZZ_SEED", "20261218"))
ROUNDS = 60


def frames(written: bytes, crc: bool) -> list[tuple[str, int, bytes]]:
    """What the sender wrote, parsed: ("block", seq, data) with its header, complement and
    check verified, ("eot", -1, b""), ("can", -1, b""). A block sent again (the same
    packet right after itself) is listed once."""
    out: list[tuple[str, int, bytes]] = []
    i, last = 0, b""
    while i < len(written):
        b = written[i]
        if b in (SOH, STX):
            size = 1024 if b == STX else 128
            n = 3 + size + (2 if crc else 1)
            pkt = bytes(written[i:i + n])
            assert len(pkt) == n, f"a block cut short at {i}"
            seq, inv, data, check = pkt[1], pkt[2], pkt[3:3 + size], pkt[3 + size:]
            assert inv == 0xFF - seq, (seq, inv)
            if crc:
                assert int.from_bytes(check, "big") == binascii.crc_hqx(data, 0), seq
            else:
                assert check[0] == sum(data) & 0xFF, seq
            if pkt != last:
                out.append(("block", seq, data))
            last = pkt
            i += n
            continue
        last = b""
        if b == EOT:
            out.append(("eot", -1, b""))
        elif b == CAN:
            out.append(("can", -1, b""))
        else:
            raise AssertionError(f"a stray byte {b:#04x} at {i}")
        i += 1
    return out


def expected(protocol: str, crc: bool, files: list[tuple[str, bytes, float]]
             ) -> list[tuple[str, int, bytes]]:
    """The frames a transfer of `files` must write (computed here, not by the sender)."""
    big = protocol in ("xmodem-1k", "ymodem") and crc
    out: list[tuple[str, int, bytes]] = []

    def blocks(data: bytes) -> None:
        seq, pos = 1, 0
        while pos < len(data):
            size = 1024 if big and len(data) - pos > 128 else 128
            chunk = data[pos:pos + size]
            out.append(("block", seq & 0xFF, chunk + bytes([SUB]) * (size - len(chunk))))
            pos, seq = pos + len(chunk), seq + 1

    if protocol != "ymodem":
        blocks(files[0][1])
        out.append(("eot", -1, b""))
        return out
    for name, data, mtime in files:
        base = name.replace("\\", "/").rsplit("/", 1)[-1].encode("utf-8")[:xmodem.NAME_MAX]
        head = base + b"\0" + f"{len(data)} {int(mtime):o} 0".encode()
        size = 128 if len(head) <= 128 else 1024
        out.append(("block", 0, head + b"\0" * (size - len(head))))
        blocks(data)
        out += [("eot", -1, b""), ("eot", -1, b"")]   # (the first one NAKed)
    out.append(("block", 0, b"\0" * 128))
    return out


def _name(r: random.Random) -> str:
    return r.choice([
        "u-boot.bin", "fw.img", "dir/sub/kernel.itb", "C:\\images\\rootfs.ext4",
        "ürün-ş.bin", "x" * 300 + ".bin", "a" * 120 + ".bin", "env"])


def _size(r: random.Random) -> int:
    return r.choice([0, 1, 127, 128, 129, 1023, 1024, 1025, 1152, 1153,
                     r.randint(0, 5000), r.randint(0, 5000)])


async def _one(r: random.Random, note: str) -> int:
    protocol = r.choice(xmodem.PROTOCOLS)
    crc = protocol == "ymodem" or r.random() < 0.6
    nfiles = r.randint(1, 3) if protocol == "ymodem" else 1
    files = [(_name(r), payload(_size(r), r.randint(0, 255)), r.choice([0, 1700000000.5]))
             for _ in range(nfiles)]
    want = expected(protocol, crc, files)
    data_seqs = sorted({seq for kind, seq, _ in want if kind == "block" and seq})
    corrupt = set(r.sample(data_seqs, min(len(data_seqs), r.choice([0, 0, 1, 2]))))
    rx, wire, s = setup(crc=crc, ymodem=protocol == "ymodem", corrupt=corrupt)
    rx.begin()
    sources = [xmodem.BytesSource(n, d, m) for n, d, m in files]
    seen = []
    status = await xmodem.send(s, protocol, sources, block_timeout=5, progress=seen.append)
    await s.close()
    got = frames(bytes(wire.written), status["crc"])
    assert status["crc"] is crc, (note, status)
    assert got == want, f"{note}: {protocol} crc={crc} sizes={[len(d) for _, d, _ in files]}"
    nblocks = sum(1 for kind, _s, _d in want if kind == "block")
    assert status["blocks"] == nblocks and status["retries"] == len(corrupt), (note, status)
    assert status["bytes"] == sum(len(d) for _, d, _ in files) == status["total"]
    assert seen and seen[-1] == {**status, "elapsed_s": seen[-1]["elapsed_s"]}
    if protocol == "ymodem":
        names = [n.replace("\\", "/").rsplit("/", 1)[-1] for n, _, _ in files]
        assert [(n, size) for n, size, _ in rx.files] == [
            (n.encode()[:xmodem.NAME_MAX].decode(), len(d)) for n, (_x, d, _m) in
            zip(names, files)], (note, rx.files)
        assert [d for _n, _sz, d in rx.files] == [d for _n, d, _m in files], note
    else:
        data = files[0][1]
        assert rx.files[0][2][:len(data)] == data, note
    return len(corrupt)


def test_framing_fuzz():
    """Random transfers: every byte the sender wrote is the frame it must be."""
    r = random.Random(SEED)

    async def main():
        corrupted = 0
        with mock.patch.object(xmodem, "RESEND_SETTLE_S", 0.01):
            for i in range(ROUNDS):
                corrupted += await _one(r, f"seed {SEED} round {i}")
        return corrupted

    t0 = time.monotonic()
    corrupted = asyncio.run(main())
    print(f"framing: {ROUNDS} random transfers (all protocols, CRC / checksum, sizes, names, "
          f"{corrupted} corrupted blocks) frame for frame as expected, seed {SEED} "
          f"({time.monotonic() - t0:.1f} s)  OK")


def test_block_numbers_wrap():
    """A file of 300 blocks: block numbers go 1 .. 255, 0, 1 ... and the receiver has it."""
    async def main():
        rx, wire, s = setup(crc=False)
        rx.begin()
        data = payload(300 * 128 - 5, 9)
        status = await xmodem.send(s, "xmodem", [xmodem.BytesSource("big.bin", data)])
        await s.close()
        got = frames(bytes(wire.written), False)
        seqs = [seq for kind, seq, _ in got if kind == "block"]
        assert seqs == [(i + 1) & 0xFF for i in range(300)], seqs[250:260]
        assert status["blocks"] == 300 and rx.files[0][2][:len(data)] == data
        assert rx.files[0][2][len(data):] == bytes([SUB]) * 5
    asyncio.run(main())
    print("block numbers: 300 blocks wrap after 255 to 0, the file arrives whole  OK")


def test_constructor_and_header():
    s = engine.Session(object(), engine.Inbox())
    one = [xmodem.BytesSource("a", b"x")]
    for protocol, files, words in (("zmodem", one, "protocol must be one of xmodem, "
                                                   "xmodem-1k, ymodem"),
                                   ("xmodem", one * 2, "XMODEM sends one file"),
                                   ("xmodem-1k", [], "YMODEM one or more"),
                                   ("ymodem", [], "XMODEM sends one file")):
        try:
            xmodem.Transfer(s, protocol, files)
            raise AssertionError(f"{protocol} with {len(files)} files")
        except ValueError as e:
            assert words in str(e), (protocol, e)
    h = xmodem.Transfer._header
    assert h(None) == b""
    assert h(xmodem.BytesSource("C:\\fw\\u-boot.bin", b"x" * 1000, 1700000000.9)) == \
        b"u-boot.bin\x00" + f"1000 {1700000000:o} 0".encode()
    assert h(xmodem.BytesSource("dir/ş.bin", b"", 0)) == "ş.bin".encode() + b"\x000 0 0"
    assert h(xmodem.BytesSource("n" * 400, b"")).startswith(b"n" * 255 + b"\x00")
    t = xmodem.Transfer(s, "ymodem", [xmodem.BytesSource("a", b"x"), xmodem.BytesSource("b", b"yz")],
                        byte_s=0.001)
    st = t.status()
    assert (st["total"], st["files"], st["file"], st["crc"], st["bytes"]) == (3, 2, "a", True, 0)
    assert t.byte_s == 0.001
    t.rx.close()
    print("Transfer: unknown protocol / file counts refused; block 0 header (basename, "
          "size, octal mtime, NAME_MAX)  OK")


class EotNaker(Receiver):
    """Answers every EOT with NAK."""

    def on_bytes(self, data: bytes) -> None:
        if data == bytes([EOT]):
            self.eots += 1
            self.say(NAK)
            return
        super().on_bytes(data)


class NoC(Receiver):
    """A YMODEM receiver that ACKs block 0 but never asks for the data."""

    def say(self, *b: int) -> None:
        super().say(*(x for x in b if x != ord("C") or not self.cur_name))


class CancelAfterResend(Receiver):
    """Loses the answer to block 1's first copy, ACKs the second, then cancels."""

    def __init__(self, inbox):
        super().__init__(inbox, crc=True, silent_once={1})
        self.cancel_sent = False

    def say(self, *b: int) -> None:
        super().say(*b)
        if b == (ACK,) and self.blocks == 1 and not self.cancel_sent:
            self.cancel_sent = True
            super().say(CAN, CAN)


class Quiet(Receiver):
    """Closes the inbox (the mapping stopped) instead of answering block `at`."""

    def __init__(self, inbox, at: int):
        super().__init__(inbox, crc=True)
        self.at = at

    def say(self, *b: int) -> None:
        if self.blocks >= self.at:
            self.inbox.close("the mapping stopped")
            return
        super().say(*b)


def _session(rx_factory, watch: bool = True):
    """(receiver, wire, session); `watch`: the session watches the inbox (a closed one
    ends it), else only the transfer sees it closing."""
    inbox = engine.Inbox()
    rx = rx_factory(inbox)
    wire = Wire(rx)
    s = engine.Session(wire, inbox)
    if watch:
        s.start()
    return rx, wire, s


async def _fails(s, protocol, files, reason, words, **kw):
    try:
        await xmodem.send(s, protocol, files, **kw)
        raise AssertionError(f"no failure ({reason})")
    except StepFailed as e:
        assert e.reason == reason and words in e.detail, (reason, words, e.reason, e.detail)
    finally:
        await s.close()


def test_failures():
    async def main():
        rx, wire, s = _session(lambda inbox: EotNaker(inbox, crc=True))
        rx.begin()
        await _fails(s, "xmodem", [xmodem.BytesSource("a", payload(200))], "transfer",
                     "the end of the file (EOT) was not acknowledged", retries=2)
        assert rx.eots == 3 and wire.written.endswith(xmodem.CANCEL), rx.eots

        rx, wire, s = _session(lambda inbox: NoC(inbox, crc=True, ymodem=True))
        rx.begin()
        t0 = time.monotonic()
        await _fails(s, "ymodem", [xmodem.BytesSource("a", payload(10))], "transfer",
                     "did not ask for the next block (C)", block_timeout=0.05, retries=1)
        assert time.monotonic() - t0 < 5 and wire.written.endswith(xmodem.CANCEL)

        rx, wire, s = _session(lambda inbox: CancelAfterResend(inbox))
        rx.begin()
        await _fails(s, "xmodem", [xmodem.BytesSource("a", payload(300))], "cancelled",
                     "the receiver cancelled the transfer", block_timeout=0.1)
        assert rx.cancel_sent and not wire.written.endswith(xmodem.CANCEL), \
            "the receiver cancelled: no CAN CAN back"

        rx, wire, s = setup(crc=True, start=False)
        rx.inbox.feed(b"## Aborted\r\n" + bytes([CAN, CAN]))
        await _fails(s, "xmodem", [xmodem.BytesSource("a", b"x")], "cancelled",
                     "the receiver cancelled the transfer", start_timeout=5)
        assert not wire.written

        rx, wire, s = setup(crc=True, start=False)
        rx.inbox.close("the mapping was stopped")
        await _fails(s, "xmodem", [xmodem.BytesSource("a", b"x")], "mapping_stopped",
                     "the mapping was stopped", start_timeout=5)

        rx, wire, s = _session(lambda inbox: Quiet(inbox, at=2), watch=False)
        rx.begin()
        await _fails(s, "xmodem-1k", [xmodem.BytesSource("a", payload(5000))],
                     "mapping_stopped", "the mapping stopped", block_timeout=5)
        assert rx.blocks == 2

        rx, wire, s = setup(crc=True, start=False)
        task = asyncio.ensure_future(xmodem.send(s, "xmodem", [xmodem.BytesSource("a", b"x")],
                                                 start_timeout=30))
        for _ in range(10):        # (any moment does: the stop comes before any block)
            await asyncio.sleep(0)
        s.stop("stopped", "stopped by a test")
        try:
            await task
            raise AssertionError("not stopped")
        except StepFailed as e:
            assert e.reason == "stopped", e.reason
        assert bytes(wire.written) == xmodem.CANCEL, "a stop before any block: CAN CAN"
        await s.close()
    asyncio.run(main())
    print("failures: EOT never ACKed, no C after block 0, the receiver cancelling after a "
          "block sent twice, CAN CAN before the start, the mapping stopping (before, during), "
          "a stop before any block (CAN CAN)  OK")


def test_file_source():
    """FileSource: read in several chunks; a file that got shorter ends the transfer
    ("ended early"); an empty one is sent as nothing."""
    folder = tempfile.mkdtemp(prefix="s2n-xframes-")

    async def main():
        path = os.path.join(folder, "img.bin")
        data = payload(1000, 4)
        with open(path, "wb") as fh:
            fh.write(data)
        src = xmodem.FileSource(path)
        assert (src.name, src.size) == ("img.bin", 1000)
        with mock.patch.object(xmodem, "READ_CHUNK", 64):
            assert await src.read(300) == data[:300]
            assert await src.read(700) == data[300:]
            assert await src.read(10) == b""
        await src.close()
        await src.close()

        short = xmodem.FileSource(path, "shrunk.bin")
        with open(path, "r+b") as fh:
            fh.truncate(500)
        rx, wire, s = setup(crc=True)
        rx.begin()
        await _fails(s, "xmodem-1k", [short], "transfer", "shrunk.bin: the file ended early")
        await short.close()

        empty = os.path.join(folder, "empty.bin")
        open(empty, "wb").close()
        rx, wire, s = setup(crc=True, ymodem=True)
        rx.begin()
        src = xmodem.FileSource(empty)
        status = await xmodem.send(s, "ymodem", [src])
        await src.close()
        await s.close()
        assert rx.files == [("empty.bin", 0, b"")] and status["bytes"] == 0
    try:
        asyncio.run(main())
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("FileSource: chunks, a file that got shorter ends it (ended early), an empty "
          "file  OK")


def main() -> None:
    test_framing_fuzz()
    test_block_numbers_wrap()
    test_constructor_and_header()
    test_failures()
    test_file_source()
    print("\nPASS: XMODEM / YMODEM framing and failures")


if __name__ == "__main__":
    main()
