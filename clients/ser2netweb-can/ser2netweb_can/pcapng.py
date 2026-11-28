"""A pcapng writer for CAN frames, enough for `| wireshark -k -i -`: one section, one
interface of link type LINKTYPE_CAN_SOCKETCAN (227) with nanosecond stamps, an Enhanced
Packet Block per frame (its direction, and the frames lost before it) and, at the end,
an Interface Statistics Block.

The packet is Linux's struct can_frame / canfd_frame as libpcap captures it on a SocketCAN
interface: the identifier with its flag bits big-endian, the payload length, the CAN FD
flags (FDF set on CAN FD frames), a reserved byte, the raw DLC of a classic frame, then
8 (classic) or 64 (CAN FD) data bytes, zero padded."""
from __future__ import annotations

import struct
from typing import BinaryIO

from .frames import F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX, Frame

LINKTYPE_CAN_SOCKETCAN = 227
SHB, IDB, EPB, ISB = 0x0A0D0D0A, 0x00000001, 0x00000006, 0x00000005
BYTE_ORDER_MAGIC = 0x1A2B3C4D
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04
# options
OPT_ENDOFOPT, OPT_COMMENT = 0, 1
SHB_USERAPPL = 4
IF_NAME, IF_DESCRIPTION, IF_TSRESOL = 2, 3, 9
EPB_FLAGS, EPB_DROPCOUNT = 2, 4
ISB_STARTTIME, ISB_ENDTIME, ISB_IFRECV, ISB_IFDROP = 2, 3, 4, 5
EPB_INBOUND, EPB_OUTBOUND = 1, 2


def _option(code: int, value: bytes) -> bytes:
    pad = (-len(value)) % 4
    return struct.pack("<HH", code, len(value)) + value + b"\0" * pad


def _options(*opts: bytes) -> bytes:
    return b"".join(opts) + struct.pack("<HH", OPT_ENDOFOPT, 0) if opts else b""


def _block(kind: int, body: bytes) -> bytes:
    length = 12 + len(body)
    return struct.pack("<II", kind, length) + body + struct.pack("<I", length)


def packet(frame: Frame) -> bytes:
    """The LINKTYPE_CAN_SOCKETCAN bytes of a frame."""
    fd = bool(frame.flags & F_FD)
    if fd:
        fd_flags = (CANFD_FDF | (CANFD_BRS if frame.flags & F_BRS else 0)
                    | (CANFD_ESI if frame.flags & F_ESI else 0))
        raw_dlc = 0
    else:
        fd_flags = 0
        raw = (frame.flags >> F_RAW_DLC_SHIFT) & 0x0F
        raw_dlc = raw if frame.length == 8 and raw > 8 else 0
    head = struct.pack(">I", frame.can_id & 0xFFFFFFFF) + bytes(
        [frame.length & 0xFF, fd_flags, 0, raw_dlc])
    return head + bytes(frame.data[:frame.length]).ljust(64 if fd else 8, b"\0")


class PcapngWriter:
    """Writes to a binary stream; call header() first, frame() per frame, end() last."""

    def __init__(self, out: BinaryIO, interface: str, description: str = "",
                 application: str = "ser2netweb-can") -> None:
        self.out = out
        self.interface = interface
        self.description = description
        self.application = application
        self.received = 0
        self.dropped = 0
        self.first_ts = 0
        self.last_ts = 0

    def header(self) -> None:
        shb = struct.pack("<IHHq", BYTE_ORDER_MAGIC, 1, 0, -1) + _options(
            _option(SHB_USERAPPL, self.application.encode("utf-8")))
        idb_opts = [_option(IF_NAME, self.interface.encode("utf-8")),
                    _option(IF_TSRESOL, bytes([9]))]
        if self.description:
            idb_opts.append(_option(IF_DESCRIPTION, self.description.encode("utf-8")))
        idb = struct.pack("<HHI", LINKTYPE_CAN_SOCKETCAN, 0, 0) + _options(*idb_opts)
        self.out.write(_block(SHB, shb) + _block(IDB, idb))

    def frame(self, frame: Frame, dropped_before: int = 0) -> None:
        """One frame; dropped_before: frames lost since the previous one (epb_dropcount)."""
        data = packet(frame)
        ts = frame.ts
        self.first_ts = self.first_ts or ts
        self.last_ts = max(self.last_ts, ts)
        self.received += 1
        self.dropped += dropped_before
        opts = [_option(EPB_FLAGS, struct.pack("<I", EPB_OUTBOUND if frame.flags & F_TX
                                                  else EPB_INBOUND))]
        if dropped_before:
            opts.append(_option(EPB_DROPCOUNT, struct.pack("<Q", dropped_before)))
        body = struct.pack("<IIIII", 0, (ts >> 32) & 0xFFFFFFFF, ts & 0xFFFFFFFF, len(data),
                           len(data)) + data + _options(*opts)
        self.out.write(_block(EPB, body))

    def end(self, ts: int = 0, comment: str = "") -> None:
        """The statistics block: frames written and lost."""
        ts = ts or self.last_ts
        opts = [_option(ISB_IFRECV, struct.pack("<Q", self.received + self.dropped)),
                _option(ISB_IFDROP, struct.pack("<Q", self.dropped))]
        if self.first_ts:
            opts.insert(0, _option(ISB_STARTTIME, struct.pack(
                "<II", (self.first_ts >> 32) & 0xFFFFFFFF, self.first_ts & 0xFFFFFFFF)))
            opts.insert(1, _option(ISB_ENDTIME, struct.pack(
                "<II", (ts >> 32) & 0xFFFFFFFF, ts & 0xFFFFFFFF)))
        if comment:
            opts.append(_option(OPT_COMMENT, comment.encode("utf-8")))
        body = struct.pack("<III", 0, (ts >> 32) & 0xFFFFFFFF, ts & 0xFFFFFFFF) + _options(*opts)
        self.out.write(_block(ISB, body))


def read_blocks(data: bytes) -> list[tuple[int, bytes]]:
    """(block type, body) of every block of a little-endian pcapng stream (for tests and
    checks; raises ValueError for a broken stream)."""
    out = []
    pos = 0
    while pos < len(data):
        if pos + 12 > len(data):
            raise ValueError("pcapng cut short")
        kind, length = struct.unpack_from("<II", data, pos)
        if length < 12 or length % 4 or pos + length > len(data):
            raise ValueError(f"bad block length {length} at {pos}")
        if struct.unpack_from("<I", data, pos + length - 4)[0] != length:
            raise ValueError(f"block lengths differ at {pos}")
        out.append((kind, data[pos + 8:pos + length - 4]))
        pos += length
    return out


def read_options(raw: bytes) -> dict[int, list[bytes]]:
    opts: dict[int, list[bytes]] = {}
    pos = 0
    while pos + 4 <= len(raw):
        code, length = struct.unpack_from("<HH", raw, pos)
        pos += 4
        if code == OPT_ENDOFOPT:
            break
        opts.setdefault(code, []).append(raw[pos:pos + length])
        pos += length + (-length) % 4
    return opts
