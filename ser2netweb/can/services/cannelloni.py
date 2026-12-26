"""cannelloni's protocol (CAN over UDP or TCP between two hosts), default port 20000.

UDP (format version 2): a datagram is a header, then its frames

    u8 version (2) | u8 op (0: data) | u8 sequence number | u16 frame count (big-endian)

and a frame is

    u32 can_id (big-endian, with Linux's EFF / RTR flags) | u8 length, bit 7 set for a CAN FD
    frame | u8 CAN FD flags (only on a CAN FD frame) | the data (none for a remote request)

The other end is the configured peer (ip:port): what this service reads goes there, and a
datagram from any other address is dropped (and counted: UDP senders are easily forged,
so the peer's address is no proof of who sent it; allowed_client_ips also applies).

TCP: this service is the server, for one client at a time; both ends first send the 12
bytes "CANNELLONIv1", then frames as above, back to back, without datagram headers.

Frames from the network go through the hub's transmit path (its policy and allow-list);
error frames are never forwarded, either way (as cannelloni)."""
from __future__ import annotations

import asyncio
import struct
from typing import Any, Iterable, Optional

from ...config import canonical_ip, host_port, udp_target
from ...engine.netguard import client_label, start_server, udp_socket
from ..frame import (CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                     FD_LENGTHS, Frame, TxRequest)
from .base import WRITE_LIMIT, Endpoint, TcpClient, TcpService

VERSION = 2
OP_DATA = 0
FD_BIT = 0x80
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04
HANDSHAKE = b"CANNELLONIv1"
HANDSHAKE_S = 5.0
HEADER = struct.Struct(">BBBH")
MAX_DATAGRAM = 1200        # bytes of a datagram this service sends (fits any path's MTU)
_ID = struct.Struct(">I")


class PacketError(ValueError):
    """Data that is no cannelloni packet (or frame)."""


def encode_frame(f: Frame) -> bytes:
    """A frame as cannelloni writes it ("" for an error frame)."""
    if f.can_id & CAN_ERR_FLAG:
        return b""
    if f.flags & F_FD:
        flags = CANFD_FDF | (CANFD_BRS if f.flags & F_BRS else 0) | \
            (CANFD_ESI if f.flags & F_ESI else 0)
        return _ID.pack(f.can_id) + bytes([f.length | FD_BIT, flags]) + f.data
    head = _ID.pack(f.can_id) + bytes([f.length])
    return head if f.can_id & CAN_RTR_FLAG else head + f.data[:f.length]


def encode_packets(frames: Iterable[Frame], seq: int) -> tuple[list[bytes], int]:
    """The datagrams of frames (each at most MAX_DATAGRAM bytes), numbered from `seq`; and
    the next sequence number."""
    out: list[bytes] = []
    parts: list[bytes] = []
    size = HEADER.size

    def flush() -> None:
        nonlocal seq, size
        out.append(HEADER.pack(VERSION, OP_DATA, seq, len(parts)) + b"".join(parts))
        seq = (seq + 1) & 0xFF
        parts.clear()
        size = HEADER.size

    for f in frames:
        data = encode_frame(f)
        if not data:
            continue
        if parts and size + len(data) > MAX_DATAGRAM:
            flush()
        parts.append(data)
        size += len(data)
    if parts:
        flush()
    return out, seq


def _frame_at(buf: bytes | bytearray, pos: int) -> Optional[tuple[TxRequest, int, bool]]:
    """The frame at `pos` (as a TxRequest), the position after it and whether it is an
    error frame; None when the frame is not complete yet. Raises PacketError."""
    if len(buf) - pos < 5:
        return None
    can_id = _ID.unpack_from(buf, pos)[0]
    length = buf[pos + 4]
    pos += 5
    fd = bool(length & FD_BIT)
    length &= 0x7F
    flags = 0
    if fd:
        if len(buf) - pos < 1:
            return None
        flags = F_FD | (F_BRS if buf[pos] & CANFD_BRS else 0)
        pos += 1
        if length not in FD_LENGTHS:
            raise PacketError(f"a CAN FD frame of {length} bytes")
    elif length > 8:
        raise PacketError(f"a CAN frame of {length} bytes")
    remote = bool(can_id & CAN_RTR_FLAG) and not fd
    if remote:
        data = b""
    else:
        if len(buf) - pos < length:
            return None
        data = bytes(buf[pos:pos + length])
        pos += length
    return TxRequest(0, can_id, flags, length, data, 0, 0), pos, bool(can_id & CAN_ERR_FLAG)


def decode_packet(data: bytes) -> tuple[int, list[TxRequest], int]:
    """A UDP datagram: (its sequence number, its frames but error frames, how many error
    frames it had). Raises PacketError."""
    if len(data) < HEADER.size:
        raise PacketError("a datagram shorter than the header")
    version, op, seq, count = HEADER.unpack_from(data)
    if version != VERSION:
        raise PacketError(f"format version {version} (2 expected)")
    if op != OP_DATA:
        raise PacketError(f"operation {op} (0, data, expected)")
    pos, frames, errors = HEADER.size, [], 0
    for _ in range(count):
        got = _frame_at(data, pos)
        if got is None:
            raise PacketError("a datagram cut short")
        request, pos, error = got
        if error:
            errors += 1
        else:
            frames.append(request)
    return seq, frames, errors


def decode_stream(buf: bytearray) -> tuple[list[TxRequest], int]:
    """The complete frames at the start of a TCP stream's buffer (taken out of it), but
    error frames; and how many error frames there were. Raises PacketError."""
    pos, frames, errors = 0, [], 0
    while True:
        got = _frame_at(buf, pos)
        if got is None:
            break
        request, pos, error = got
        if error:
            errors += 1
        else:
            frames.append(request)
    del buf[:pos]
    return frames, errors


class _UdpNet:
    """What netguard.udp_socket reads of a mapping's network settings."""

    def __init__(self, bind_ip: str, port: int) -> None:
        self.bind_ip, self.port = bind_ip, port
        self.both_families = False
        self.udp_broadcast = False


class _UdpPeer(Endpoint):
    """The configured UDP peer, as a session of the hub."""

    def __init__(self, service: CannelloniService, ip: str, port: int) -> None:
        super().__init__(service, ip, port)
        self.address = (ip, port)
        self.task: Optional[asyncio.Task[None]] = None
        self.seq = 0
        self.received = 0           # datagrams

    def details(self) -> dict[str, Any]:
        return {"udp": True, "datagrams": self.received}


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, service: CannelloniService) -> None:
        self.service = service

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self.service.datagram(data, addr)

    def error_received(self, exc: Exception) -> None:   # (an ICMP error of a send)
        self.service.log_often(f"UDP: {exc}")


class CannelloniTcpClient(TcpClient):
    want_errors = False

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self._buf = bytearray()

    async def started(self) -> None:
        self.send(HANDSHAKE)
        try:
            got = await asyncio.wait_for(self.reader.readexactly(len(HANDSHAKE)), HANDSHAKE_S)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
            self.close("no cannelloni handshake")
            return
        if got != HANDSHAKE:
            self.error_seen()
            self.close("not a cannelloni handshake")

    def received(self, data: bytes) -> None:
        self._buf += data
        try:
            frames, errors = decode_stream(self._buf)
        except PacketError as e:
            self.error_seen()
            self.close(f"not cannelloni data: {e}")
            return
        if errors:
            self.error_seen(errors)
        if frames:
            self.submit(frames)

    def frames(self, batch: list[Frame]) -> bytes:
        parts = [encode_frame(f) for f in batch]
        out = [p for p in parts if p]
        self.count_out(len(out))
        return b"".join(out)


class CannelloniService(TcpService):
    name = "cannelloni"
    client_class = CannelloniTcpClient
    restart_keys = ("bind_ip", "port", "udp", "tcp", "peer")

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.udp: Optional[_UdpPeer] = None
        self.peer_address: Optional[tuple[str, int]] = None
        self.problem = ""         # why the UDP part does not run
        self.foreign = 0          # datagrams from others than the peer

    def max_clients(self) -> int:
        return 1                  # (TCP: one client, as cannelloni)

    async def open(self) -> None:
        cfg = self.cfg
        loop = asyncio.get_running_loop()
        if cfg.udp and self.transport is None and self.peer_address is None:
            try:
                self.peer_address = udp_target(cfg.peer)
            except ValueError as e:
                problem, self.problem = self.problem, f"UDP: no peer: {e}"
                if cfg.tcp and self.problem != problem:   # (said once, not at each retry)
                    self.warning(f"{self.problem}; only TCP runs")
        if cfg.udp and self.transport is None and self.peer_address is not None:
            net: Any = _UdpNet(cfg.bind_ip, int(cfg.port))
            sock = await udp_socket(net)  # (netguard.BindError)
            transport, _proto = await loop.create_datagram_endpoint(
                lambda: _UdpProtocol(self), sock=sock)
            self.transport = transport
            self.port = sock.getsockname()[1]
            self.problem = ""
            self._udp_start()
        if cfg.tcp and self.listener is None:
            self.listener = await start_server(self._connected, self.bind_hosts(),
                                               int(cfg.port), log=self.info)
        parts = []
        if self.transport is not None and self.peer_address is not None:
            parts.append(f"UDP {host_port(cfg.bind_ip, self.port)} with "
                         f"{host_port(*self.peer_address)}")
        if self.listener is not None:
            parts.append(f"TCP {host_port(cfg.bind_ip, self.port)}")
        self.where = ", ".join(parts)
        if not parts:   # (the settings' fault: no retry helps, a change starts it afresh)
            raise ValueError(self.problem or "nothing to listen on")

    async def close(self) -> None:
        self._udp_stop()
        transport, self.transport = self.transport, None
        if transport is not None:
            transport.close()
        await super().close()

    def attached(self) -> None:
        self._udp_start()

    def detached(self) -> None:
        super().detached()
        self._udp_stop()

    def update(self, cfg: Any) -> bool:
        if not super().update(cfg):
            return False
        if self.udp is not None:
            if not self.allowed(self.udp.ip):
                self._udp_stop()
            else:
                self.udp.set_tx(self.may_tx())
        else:
            self._udp_start()
        return True

    def snapshot(self) -> dict[str, Any]:
        snap = super().snapshot()
        if self.udp is not None:
            snap["clients"].append(self.udp.describe())
        snap["peer"] = host_port(*self.peer_address) if self.peer_address else ""
        snap["foreign"] = self.foreign
        if self.problem and not snap["error"]:
            snap["error"] = self.problem
        return snap

    # ------------------------------------------------------------------ UDP
    def _udp_start(self) -> None:
        hub = self.hub
        if hub is None or self.transport is None or self.peer_address is None \
                or self.udp is not None or not self.allowed(self.peer_address[0]):
            return
        peer = _UdpPeer(self, *self.peer_address)
        peer.open_session(hub, want_errors=False)
        peer.task = asyncio.get_running_loop().create_task(self._udp_out(peer),
                                                          name="can-cannelloni-udp")
        self.udp = peer

    def _udp_stop(self) -> None:
        peer, self.udp = self.udp, None
        if peer is not None:
            if peer.task is not None:
                peer.task.cancel()
            peer.close_session()

    async def _udp_out(self, peer: _UdpPeer) -> None:
        while self.udp is peer:
            item = await peer.sink.get()
            if item[0] == "event":
                if item[1] == "tx":
                    peer.tx_result(item[2])
                elif item[1] == "closed":
                    return
                continue
            transport = self.transport
            if transport is None:
                return
            packets, peer.seq = encode_packets(item[1], peer.seq)
            for packet in packets:
                count = HEADER.unpack_from(packet)[3]
                if getattr(transport, "get_write_buffer_size", lambda: 0)() > WRITE_LIMIT:
                    self.lost += count     # (the network takes them slower than they come)
                    continue
                peer.count_out(count)
                transport.sendto(packet, peer.address)

    def datagram(self, data: bytes, addr: Any) -> None:
        peer = self.udp
        ip = canonical_ip(str(addr[0])) if isinstance(addr, tuple) and addr else str(addr)
        port = addr[1] if isinstance(addr, tuple) and len(addr) > 1 else 0
        if peer is None or (ip, port) != peer.address:
            if (ip, port) != self.peer_address:
                why = f"not the peer {host_port(*self.peer_address)}" \
                    if self.peer_address else "no peer is set"
            elif not self.allowed(ip):
                why = "not in allowed list"
            else:
                why = "the CAN bus is not running"
            self.foreign += 1
            self.refused += 1
            self.log_refusal(f"rejected {client_label(ip, port)}: {why}")
            return
        peer.received += 1
        try:
            _seq, frames, errors = decode_packet(data)
        except PacketError as e:
            peer.error_seen()
            self.log_often(f"a datagram of {peer.peer} is not cannelloni data: {e}")
            return
        if errors:
            peer.error_seen(errors)
        if frames:
            peer.submit(frames)
