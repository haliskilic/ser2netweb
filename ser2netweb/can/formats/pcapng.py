"""pcapng with LINKTYPE_CAN_SOCKETCAN (227), what Wireshark, tshark and tcpdump read; and a
reader of such pcapng and of classic pcap files.

A packet is the frame as Linux has it, the identifier big-endian:

    u32 can_id   (with CAN_EFF_FLAG / CAN_RTR_FLAG / CAN_ERR_FLAG, big-endian)
    u8  length
    u8  FD flags (0x01 BRS, 0x02 ESI, 0x04 FDF: a CAN FD frame), 0 for a classic frame
    u8  reserved
    u8  len8_dlc (the raw DLC 9..15 of a classic frame of 8 bytes, else 0)
    data, padded to 8 bytes (classic) or 64 (CAN FD) as Linux captures do

The file has one interface description block per bus (named after it, time stamps in
ns) and an enhanced packet block per frame, with the direction (inbound / outbound) and
the frame's sequence number (epb_packetid) as options. ``PcapngEncoder`` gives these as
bytes, piece by piece, for a live stream into Wireshark as well as for a file."""
from __future__ import annotations

import struct
from typing import Iterable, Iterator

from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, F_BRS,
                     F_ESI, F_FD, F_TX, FD_LENGTHS, Frame, raw_dlc)
from ._base import Encoder, FormatError, Reader, Record, Source, make_frame

LINKTYPE_CAN_SOCKETCAN = 227
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04
CANXL_XLF = 0x80            # byte 4 of a CAN XL frame (not read)
CAN_MTU, CANFD_MTU = 16, 72

SHB, IDB, SPB, EPB, OPB = 0x0A0D0D0A, 0x00000001, 0x00000003, 0x00000006, 0x00000002
BYTE_ORDER_MAGIC = 0x1A2B3C4D
OPT_END, OPT_COMMENT = 0, 1
SHB_USERAPPL = 4
IF_NAME, IF_DESCRIPTION, IF_TSRESOL, IF_TSOFFSET = 2, 3, 9, 14
EPB_FLAGS, EPB_DROPCOUNT, EPB_PACKETID = 2, 4, 5
FLAG_INBOUND, FLAG_OUTBOUND = 1, 2
SNAPLEN = 262144
MAX_BLOCK = 16 << 20        # a block this long is a broken file, not a CAN capture
PCAP_MAGIC_US, PCAP_MAGIC_NS = 0xA1B2C3D4, 0xA1B23C4D


def _option(code: int, value: bytes) -> bytes:
    return struct.pack("<HH", code, len(value)) + value + b"\x00" * (-len(value) % 4)


def _block(kind: int, body: bytes) -> bytes:
    size = 12 + len(body)
    return struct.pack("<II", kind, size) + body + struct.pack("<I", size)


def packet(frame: Frame) -> bytes:
    """The LINKTYPE_CAN_SOCKETCAN bytes of a frame."""
    if frame.flags & F_FD and not frame.can_id & CAN_ERR_FLAG:
        fd = CANFD_FDF | (CANFD_BRS if frame.flags & F_BRS else 0) | \
            (CANFD_ESI if frame.flags & F_ESI else 0)
        return struct.pack(">IBBBB", frame.can_id, frame.length, fd, 0, 0) + frame.data.ljust(64, b"\x00")
    data = b"" if frame.can_id & CAN_RTR_FLAG else frame.data
    return struct.pack(">IBBBB", frame.can_id, frame.length, 0, 0, raw_dlc(frame.flags)) + \
        data[:8].ljust(8, b"\x00")


class PcapngEncoder(Encoder):
    """`application`: what the section header names as the writer; `descriptions`: an
    interface description (if_description) per bus name."""

    name = "pcapng"
    extension = ".pcapng"
    media_type = "application/x-pcapng"

    def __init__(self, *, start_ns: int | None = None, buses: Iterable[str] = (),
                 application: str = "ser2netweb", descriptions: dict[str, str] | None = None) -> None:
        super().__init__(start_ns=start_ns, buses=list(buses))
        self.application = application
        self.descriptions = dict(descriptions or {})
        self.interfaces: dict[str, int] = {}
        self._dropped = 0
        self._comments: list[str] = []

    def note_dropped(self, count: int) -> None:
        """Frames lost before the next one (it carries the count as epb_dropcount, which
        Wireshark shows)."""
        self._dropped += max(0, count)

    notes = True

    def _note(self, text: str) -> bytes:
        # (an opt_comment of the next packet, which Wireshark shows with it)
        if len(self._comments) < 16:
            self._comments.append(text)
        return b""

    def _interface(self, bus: str) -> bytes:
        self.interfaces[bus] = len(self.interfaces)
        opts = b""
        if bus:
            opts += _option(IF_NAME, bus.encode("utf-8", "replace")[:255])
        if self.descriptions.get(bus):
            opts += _option(IF_DESCRIPTION, self.descriptions[bus].encode("utf-8", "replace")[:1024])
        opts += _option(IF_TSRESOL, b"\x09") + _option(OPT_END, b"")
        return _block(IDB, struct.pack("<HHI", LINKTYPE_CAN_SOCKETCAN, 0, SNAPLEN) + opts)

    def _head(self) -> bytes:
        opts = _option(SHB_USERAPPL, self.application.encode("utf-8", "replace")[:255]) + \
            _option(OPT_END, b"")
        out = [_block(SHB, struct.pack("<IHHq", BYTE_ORDER_MAGIC, 1, 0, -1) + opts)]
        out += [self._interface(bus) for bus in self.buses if bus not in self.interfaces]
        return b"".join(out)

    def _frame(self, frame: Frame, bus: str) -> bytes:
        out = b""
        if bus not in self.interfaces:
            out = self._interface(bus)
        data = packet(frame)
        ts = max(0, frame.ts)
        opts = _option(EPB_FLAGS, struct.pack("<I", FLAG_OUTBOUND if frame.flags & F_TX else FLAG_INBOUND))
        if frame.seq > 0:
            opts += _option(EPB_PACKETID, struct.pack("<Q", frame.seq))
        if self._dropped:
            opts += _option(EPB_DROPCOUNT, struct.pack("<Q", self._dropped))
            self._dropped = 0
        for text in self._comments:
            opts += _option(OPT_COMMENT, text.encode("utf-8", "replace")[:1024])
        self._comments.clear()
        body = struct.pack("<IIIII", self.interfaces[bus], ts >> 32, ts & 0xFFFFFFFF, len(data),
                           len(data)) + data + b"\x00" * (-len(data) % 4) + opts + _option(OPT_END, b"")
        return out + _block(EPB, body)


def frame_of_packet(data: bytes, seq: int, ts: int, tx: bool) -> Frame:
    """The Frame of a LINKTYPE_CAN_SOCKETCAN packet; ValueError when it is none."""
    if len(data) < 8:
        raise ValueError(f"a CAN packet of {len(data)} bytes (at least 8)")
    can_id, length, fdflags, _res, len8 = struct.unpack_from(">IBBBB", data)
    if length & CANXL_XLF:
        raise ValueError("a CAN XL frame")
    fd = bool(fdflags & CANFD_FDF) or length > 8 or (len(data) == CANFD_MTU and not can_id & CAN_ERR_FLAG
                                                       and not can_id & CAN_RTR_FLAG)
    if length > (64 if fd else 8) or (fd and length not in FD_LENGTHS):
        raise ValueError(f"payload length {length}")
    payload = data[8:8 + length]
    if can_id & CAN_RTR_FLAG and not fd:
        payload = b""
    elif len(payload) < length:
        raise ValueError(f"cut packet: {len(payload)} of {length} data bytes")
    if can_id & CAN_ERR_FLAG:
        can_id = CAN_ERR_FLAG | (can_id & CAN_EFF_MASK)
        fd = False
    elif not can_id & CAN_EFF_FLAG and can_id & CAN_EFF_MASK > CAN_SFF_MASK:
        raise ValueError(f"identifier out of range: {can_id & CAN_EFF_MASK:X}")
    return make_frame(seq, ts, can_id, fd=fd, brs=fd and bool(fdflags & CANFD_BRS),
                      esi=fd and bool(fdflags & CANFD_ESI), tx=tx, data=payload, length=length,
                      dlc=len8 if not fd else 0)


class _Interface:
    def __init__(self, linktype: int, name: str) -> None:
        self.linktype = linktype
        self.name = name
        self.resol = (10, 6)          # 10^-6 s
        self.offset_ns = 0
        self.told = False

    def ns(self, ts: int) -> int:
        base, power = self.resol
        if base == 10:
            value = ts * 10 ** (9 - power) if power <= 9 else ts // 10 ** (power - 9)
        else:
            value = (ts * 1_000_000_000) >> power
        return value + self.offset_ns


class PcapReader(Reader):
    """Reads pcapng and pcap files (µs and ns, either byte order); packets of interfaces
    that are not LINKTYPE_CAN_SOCKETCAN are skipped and counted. ``dropped`` adds up the
    drop counts the file reports."""

    name = "pcapng"

    def __init__(self, source: Source) -> None:
        super().__init__(source)
        self.dropped = 0

    def _read(self, n: int) -> bytes:
        data: bytes = self._file.read(n)
        return data

    def _records(self) -> Iterator[Record]:
        head = self._read(4)
        if len(head) < 4:
            raise FormatError("empty file")
        if head == struct.pack("<I", SHB):
            yield from self._pcapng(head)
            return
        for order in ("<", ">"):
            (magic,) = struct.unpack(order + "I", head)
            if magic in (PCAP_MAGIC_US, PCAP_MAGIC_NS):
                yield from self._pcap(order, magic == PCAP_MAGIC_NS)
                return
        raise FormatError("neither a pcapng nor a pcap file")

    def _packet(self, iface: _Interface, data: bytes, ts: int, tx: bool, seq: int,
                where: str) -> Record | None:
        if iface.linktype != LINKTYPE_CAN_SOCKETCAN:
            if iface.told:
                self.skipped += 1
            else:
                iface.told = True
                self._skip(where, f"interface {iface.name or '?'} has link type {iface.linktype}, "
                           f"not CAN ({LINKTYPE_CAN_SOCKETCAN}); its packets are skipped")
            return None
        if not data:     # (a packet that only carries comments, as this server's notes)
            return None
        try:
            frame = frame_of_packet(data, self._next_seq(seq), ts, tx)
        except ValueError as e:
            self._skip(where, str(e))
            return None
        return Record(frame, iface.name)

    def _pcap(self, order: str, nano: bool) -> Iterator[Record]:
        rest = self._read(20)
        if len(rest) < 20:
            raise FormatError("cut pcap header")
        _vmaj, _vmin, _zone, _sig, _snap, network = struct.unpack(order + "HHiIII", rest)
        iface = _Interface(network & 0x0FFFFFFF, "")
        n = 0
        while True:
            rec = self._read(16)
            if not rec:
                return
            n += 1
            if len(rec) < 16:
                self._skip(f"packet {n}", "cut record header")
                return
            sec, frac, incl, _orig = struct.unpack(order + "IIII", rec)
            if incl > MAX_BLOCK:
                self._skip(f"packet {n}", f"record of {incl} bytes: broken file")
                return
            data = self._read(incl)
            if len(data) < incl:
                self._skip(f"packet {n}", "cut record")
                return
            ts = sec * 1_000_000_000 + (frac if nano else frac * 1000)
            got = self._packet(iface, data, ts, False, 0, f"packet {n}")
            if got is not None:
                yield got

    def _pcapng(self, head: bytes) -> Iterator[Record]:
        order = "<"
        ifaces: list[_Interface] = []
        n = 0
        pending = head
        while True:
            raw = pending + self._read(8 - len(pending))
            pending = b""
            if not raw:
                return
            n += 1
            where = f"block {n}"
            if len(raw) < 8:
                self._skip(where, "cut block header")
                return
            if raw[:4] == struct.pack("<I", SHB):
                magic = self._read(4)
                if magic == struct.pack("<I", BYTE_ORDER_MAGIC):
                    order = "<"
                elif magic == struct.pack(">I", BYTE_ORDER_MAGIC):
                    order = ">"
                else:
                    raise FormatError("pcapng section header without its byte-order magic")
                (size,) = struct.unpack(order + "I", raw[4:8])
                if not 28 <= size <= MAX_BLOCK or size % 4:
                    raise FormatError(f"pcapng section header of {size} bytes")
                self._read(size - 12)          # versions, section length, options
                ifaces = []                    # a new section: its own interfaces
                continue
            kind, size = struct.unpack(order + "II", raw)
            if size < 12 or size % 4 or size > MAX_BLOCK:
                self._skip(where, f"block of {size} bytes: broken file")
                return
            body = self._read(size - 8)
            if len(body) < size - 8:
                self._skip(where, "cut block")
                return
            body = body[:-4]
            try:
                if kind == IDB:
                    ifaces.append(self._idb(order, body, len(ifaces)))
                elif kind in (EPB, OPB):
                    got = self._epb(order, body, ifaces, kind, where)
                    if got is not None:
                        yield got
                elif kind == SPB:
                    if not ifaces:
                        raise ValueError("a packet before any interface")
                    (orig,) = struct.unpack_from(order + "I", body)
                    cap = min(orig, len(body) - 4)
                    got = self._packet(ifaces[0], body[4:4 + cap], 0, False, 0, where)
                    if got is not None:
                        yield got
            except (struct.error, ValueError, IndexError) as e:
                self._skip(where, str(e) or "unreadable block")

    def _options(self, order: str, data: bytes) -> Iterator[tuple[int, bytes]]:
        pos = 0
        while pos + 4 <= len(data):
            code, length = struct.unpack_from(order + "HH", data, pos)
            if code == OPT_END:
                return
            value = data[pos + 4:pos + 4 + length]
            pos += 4 + length + (-length % 4)
            yield code, value

    def _idb(self, order: str, body: bytes, index: int) -> _Interface:
        linktype, _res, _snap = struct.unpack_from(order + "HHI", body)
        iface = _Interface(linktype, f"if{index}")
        for code, value in self._options(order, body[8:]):
            if code == IF_NAME and value:
                iface.name = value.rstrip(b"\x00").decode("utf-8", "replace") or iface.name
            elif code == IF_TSRESOL and value:
                v = value[0]
                iface.resol = (2, v & 0x7F) if v & 0x80 else (10, v)
                if iface.resol[0] == 10 and iface.resol[1] > 30 or iface.resol[1] > 120:
                    raise ValueError(f"if_tsresol {v}")
            elif code == IF_TSOFFSET and len(value) == 8:
                (off,) = struct.unpack(order + "q", value)
                iface.offset_ns = off * 1_000_000_000
        return iface

    def _epb(self, order: str, body: bytes, ifaces: list[_Interface], kind: int,
             where: str) -> Record | None:
        if kind == EPB:
            index, hi, lo, cap, _orig = struct.unpack_from(order + "IIIII", body)
            start = 20
        else:
            index, drops, hi, lo, cap, _orig = struct.unpack_from(order + "HHIIII", body)
            start = 20
            if drops != 0xFFFF:
                self.dropped += drops
        if index >= len(ifaces):
            raise ValueError(f"a packet of interface {index}, which the file does not describe")
        data = body[start:start + cap]
        if len(data) < cap:
            raise ValueError("cut packet")
        tx, seq = False, 0
        for code, value in self._options(order, body[start + cap + (-cap % 4):]):
            if code == EPB_FLAGS and len(value) == 4:
                (flags,) = struct.unpack(order + "I", value)
                tx = flags & 3 == FLAG_OUTBOUND
            elif kind == EPB and code == EPB_PACKETID and len(value) == 8:
                (seq,) = struct.unpack(order + "Q", value)
            elif kind == EPB and code == EPB_DROPCOUNT and len(value) == 8:
                self.dropped += struct.unpack(order + "Q", value)[0]
        iface = ifaces[index]
        return self._packet(iface, data, iface.ns((hi << 32) | lo), tx, seq, where)


__all__ = ["LINKTYPE_CAN_SOCKETCAN", "PcapReader", "PcapngEncoder", "frame_of_packet", "packet"]
