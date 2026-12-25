"""The cannelloni service (ser2netweb/can/services/cannelloni.py) at its edges:

  * the codec, seeded: frames of every kind (11/29-bit, remote, CAN FD with BRS / ESI,
    error frames) written and read back as datagrams (split at MAX_DATAGRAM, error frames
    left out) and as a TCP stream cut at random places (error frames counted); every
    shorter prefix of a datagram is refused; mangled datagrams are refused or read
    without other exceptions;
  * UDP: no peer configured (UDP alone: an error; with TCP: TCP runs and the status says
    why UDP does not), a peer outside allowed_client_ips (its datagrams refused, then let
    in and out again live, tx changed live), a peer change starts the service afresh, the
    bus detached and attached again (datagrams refused meanwhile), a datagram that is no
    cannelloni data, a send error, the hub stopping, frames lost while the network does not
    take them;
  * TCP: a client that leaves before its handshake, error frames a client sends counted
    and not sent.

UDP and TCP sockets on 127.0.0.1. Run: python3 tests/can/test_can_services_cannelloni.py
"""
from __future__ import annotations

import copy
import logging
import os
import random
import socket
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tests._server import free_port, free_udp_port
from tests.can.test_can_services import (Bench, _wait, closed_soon, connect, peer_frames,
                                         read_until, service)
from tests.can.test_can_services_socketcand import Collect

from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                                  FD_LENGTHS, Frame)
from ser2netweb.can.services import cannelloni as cnl

SEED = int(os.environ.get("SER2NETWEB_TEST_SEED", "20261218"))
TIMEOUT = 10.0


def _random_frame(rng, seq=1):
    ext = rng.random() < 0.5
    can_id = rng.randrange(1 << 29) if ext else rng.randrange(1 << 11)
    if ext:
        can_id |= CAN_EFF_FLAG
    kind = rng.choice(("data", "remote", "fd", "error"))
    if kind == "remote":
        return Frame(seq, 0, 0, can_id | CAN_RTR_FLAG, 0, rng.randrange(9), b"", 0)
    if kind == "error":
        return Frame(seq, 0, 0, CAN_ERR_FLAG | rng.randrange(1 << 12), 0, 8, rng.randbytes(8), 0)
    if kind == "data":
        data = rng.randbytes(rng.randrange(9))
        return Frame(seq, 0, 0, can_id, 0, len(data), data, 0)
    flags = F_FD | rng.choice((0, F_BRS)) | rng.choice((0, F_ESI))
    data = rng.randbytes(rng.choice(FD_LENGTHS))
    return Frame(seq, 0, 0, can_id, flags, len(data), data, 0)


def _expected(frames):
    """What the far end reads of frames: no error frames; ESI is not taken from the
    network (the hub's transmissions never set it)."""
    return [(f.can_id, f.flags & (F_FD | F_BRS), f.length, f.data)
            for f in frames if not f.can_id & CAN_ERR_FLAG]


def _got(reqs):
    return [(r.can_id, r.flags, r.length, r.data) for r in reqs]


# ---------------------------------------------------------------------------- codec
def test_codec_seeded():
    rng = random.Random(SEED)
    for case in range(200):
        frames = [_random_frame(rng, i + 1) for i in range(rng.randrange(0, 60))]
        seq0 = rng.randrange(256)
        packets, seq = cnl.encode_packets(frames, seq0)
        try:
            assert seq == (seq0 + len(packets)) & 0xFF
            assert all(len(p) <= cnl.MAX_DATAGRAM for p in packets)
            got = []
            for n, p in enumerate(packets):
                s, reqs, errors = cnl.decode_packet(p)
                assert s == (seq0 + n) & 0xFF and errors == 0 and reqs
                got += reqs
            assert _got(got) == _expected(frames)
            # the same frames as a TCP stream, error frames in it, fed in random pieces
            stream = b"".join(cnl._ID.pack(f.can_id) + bytes([f.length]) + f.data
                              if f.can_id & CAN_ERR_FLAG else cnl.encode_frame(f)
                              for f in frames)
            buf, got, errs = bytearray(), [], 0
            pos = 0
            while pos < len(stream):
                step = rng.randrange(1, 40)
                buf += stream[pos:pos + step]
                pos += step
                reqs, e = cnl.decode_stream(buf)
                got += reqs
                errs += e
            assert not buf and _got(got) == _expected(frames)
            assert errs == sum(1 for f in frames if f.can_id & CAN_ERR_FLAG)
            # a datagram cut anywhere before its end is refused
            for p in packets[:1] if case % 3 == 0 else ():
                for cut in range(len(p)):
                    try:
                        cnl.decode_packet(p[:cut])
                    except cnl.PacketError:
                        continue
                    raise AssertionError(f"accepted a datagram cut at {cut}")
        except AssertionError:
            print(f"seed {SEED}, case {case}")
            raise
    print(f"cannelloni codec: 200 seeded sets of frames as datagrams and streams, every cut "
          f"datagram refused (seed {SEED})  OK")


def test_codec_mangled():
    rng = random.Random(SEED + 1)
    kept = 0
    for i in range(3000):
        frames = [_random_frame(rng) for _ in range(rng.randrange(1, 6))]
        packets, _seq = cnl.encode_packets(frames, 0)
        if not packets:
            continue
        data = bytearray(packets[0])
        for _ in range(rng.randrange(1, 4)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        try:
            _s, reqs, _e = cnl.decode_packet(bytes(data))
        except cnl.PacketError:
            continue
        except Exception as e:
            raise AssertionError(f"seed {SEED + 1}, case {i}: {data.hex()} raised {e!r}") from e
        kept += 1
        for r in reqs:
            assert r.length <= (64 if r.flags & F_FD else 8) and len(r.data) in (0, r.length)
    assert kept > 100, kept
    # the single refusals
    for bad, why in ((bytes.fromhex("020000000100000123") + b"\x89\x00" + bytes(9),
                      "a CAN FD frame of 9 bytes"),
                     (bytes.fromhex("0200000001000001230A") + bytes(10), "a CAN frame of 10 bytes"),
                     (bytes.fromhex("020000000100000123C0"), "a datagram cut short")):
        try:
            cnl.decode_packet(bad)
        except cnl.PacketError as e:
            assert str(e) == why, (bad.hex(), e)
        else:
            raise AssertionError(bad.hex())
    # a CAN FD frame without its flags byte yet: incomplete, nothing taken
    buf = bytearray(bytes.fromhex("0000012388"))
    assert cnl.decode_stream(buf) == ([], 0) and len(buf) == 5
    print(f"cannelloni codec: 3000 mangled datagrams refused or read sanely ({kept} read; "
          f"seed {SEED + 1}), the refusals' reasons  OK")


# ---------------------------------------------------------------------------- UDP
class Me:
    """The UDP peer this test plays."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(TIMEOUT)
        self.addr = f"127.0.0.1:{self.sock.getsockname()[1]}"

    def frames(self, n):
        out = []
        while len(out) < n:
            data, _addr = self.sock.recvfrom(4096)
            out += cnl.decode_packet(data)[1]
        return out

    def close(self):
        self.sock.close()


def _datagram(*raw):
    return struct.pack(">BBBH", 2, 0, 0, len(raw)) + b"".join(raw)


def test_udp_no_peer():
    with Collect() as log:
        bench = Bench("cnl-nopeer", {"cannelloni": service(free_udp_port(), peer="")})
        try:
            snap = bench.snapshot()["cannelloni"]
            assert snap["state"] == "error" and snap["error"].startswith("UDP: no peer"), snap
            assert snap["listen"] == "" and snap["peer"] == "", snap
            # nothing a retry could change: said once, not tried again every retry_s
            assert bench.svc("cannelloni")._retry is None, "retried with the same settings"
            assert log.count("UDP: no peer") == 1, log.lines
            # a peer set: it starts
            bench.reconfigure(cannelloni=service(free_udp_port(), peer="127.0.0.1:9"))
            snap = bench.snapshot()["cannelloni"]
            assert snap["state"] == "listening" and not snap["error"], snap
        finally:
            bench.close()
        port = free_port()
        bench = Bench("cnl-nopeer2", {"cannelloni": service(port, peer="nonsense", tcp=True)})
        try:
            snap = bench.snapshot()["cannelloni"]
            assert snap["state"] == "listening" and snap["listen"] == f"TCP 127.0.0.1:{port}", snap
            assert snap["error"].startswith("UDP: no peer"), snap
            assert log.count("; only TCP runs") == 1, log.lines
        finally:
            bench.close()
        # TCP's port in use: tried again, the UDP problem not said again each time
        old = cnl.CannelloniService.retry_s
        cnl.CannelloniService.retry_s = 0.05
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        bench = Bench("cnl-nopeer3", {"cannelloni": service(port, peer="nonsense", tcp=True)})
        try:
            tries, svc = [], bench.svc("cannelloni")
            real = svc.open

            async def counted():
                tries.append(1)
                await real()
            before = log.count("; only TCP runs")
            bench.loop.call(setattr, svc, "open", counted)
            assert _wait(lambda: len(tries) >= 3), tries
            assert log.count("; only TCP runs") == before == 2, log.lines
        finally:
            holder.close()
            cnl.CannelloniService.retry_s = old
            bench.close()
    print("cannelloni UDP without a peer: an error alone, the reason in the status with "
          "TCP running; said once  OK")


def test_udp_allowed_and_live_changes():
    me = Me()
    port = free_udp_port()
    cfg = service(port, peer=me.addr, allowed_client_ips=["10.0.0.0/8"])
    bench = Bench("cnl-allow", {"cannelloni": cfg}, fd=True)
    with Collect() as log:
        try:
            svc = bench.svc("cannelloni")
            assert svc.udp is None, "a peer outside the allowed list"
            me.sock.sendto(_datagram(bytes.fromhex("0000012301AA")), ("127.0.0.1", port))
            assert _wait(lambda: log.count("not in allowed list") == 1), log.lines
            assert bench.snapshot()["cannelloni"]["refused"] == 1
            # let in live (viewer: tx off)
            bench.reconfigure(cannelloni={**cfg, "allowed_client_ips": []})
            assert bench.svc("cannelloni") is svc and svc.udp is not None
            bench.peer.send(0x101, b"\x01")
            assert _got(me.frames(1)) == [(0x101, 0, 1, b"\x01")]
            me.sock.sendto(_datagram(bytes.fromhex("0000012301AA")), ("127.0.0.1", port))
            assert _wait(lambda: svc.errors == 1), "a send of a viewer refused"
            # tx on live: the same peer may send
            bench.reconfigure(cannelloni={**cfg, "allowed_client_ips": [], "tx": True})
            assert svc.udp.session.may_tx
            me.sock.sendto(_datagram(bytes.fromhex("0000012301AA")), ("127.0.0.1", port))
            assert peer_frames(bench, 1)[0].data == b"\xAA"
            # a datagram that is no cannelloni data: counted and logged (the lines that can
            # come often go through svc.log_often, at most one a minute: collected here)
            often: list[str] = []
            bench.loop.call(setattr, svc, "log_often", often.append)
            me.sock.sendto(b"\x01\x00\x00\x00\x00", ("127.0.0.1", port))
            assert _wait(lambda: svc.errors == 2)
            assert often == [f"a datagram of {me.addr} is not cannelloni data: format "
                             "version 1 (2 expected)"], often
            # an error of a send (an ICMP message about one) is logged
            bench.loop.call(svc.transport.get_protocol().error_received,
                            ConnectionRefusedError(111, "Connection refused"))
            assert often[-1] == "UDP: [Errno 111] Connection refused", often
            # out of the allowed list again: the peer's session ends
            session = svc.udp.session
            bench.reconfigure(cannelloni={**cfg, "tx": True})
            assert svc.udp is None and session.closed
            # another peer: the service starts afresh
            other = Me()
            try:
                bench.reconfigure(cannelloni={**cfg, "allowed_client_ips": [], "peer": other.addr})
                assert bench.svc("cannelloni") is not svc
                assert bench.snapshot()["cannelloni"]["peer"] == other.addr
                bench.peer.send(0x102, b"\x02")
                assert _got(other.frames(1)) == [(0x102, 0, 1, b"\x02")]
            finally:
                other.close()
        finally:
            bench.close()
            me.close()
    print("cannelloni UDP: a peer outside the allowed list refused, let in, given tx and "
          "shut out again live; a peer change restarts; bad data and send errors logged  OK")


def test_udp_bus_detached_and_stopped():
    me = Me()
    port = free_udp_port()
    bench = Bench("cnl-detach", {"cannelloni": service(port, peer=me.addr, tx=True)})
    with Collect() as log:
        try:
            svc = bench.svc("cannelloni")
            # the bus starts afresh: detached (no peer session), datagrams refused
            bench.loop.call(bench.set.detach)
            assert svc.udp is None and svc.transport is not None
            me.sock.sendto(_datagram(bytes.fromhex("0000012301AA")), ("127.0.0.1", port))
            assert _wait(lambda: log.count("the CAN bus is not running") == 1), log.lines
            assert svc.foreign == 1
            # attached to the hub again: frames flow both ways
            bench.loop.run(bench.set.apply(copy.deepcopy(bench.cfg), bench.hub))
            assert bench.svc("cannelloni") is svc and svc.udp is not None
            bench.peer.send(0x103, b"\x03")
            assert _got(me.frames(1)) == [(0x103, 0, 1, b"\x03")]
            me.sock.sendto(_datagram(bytes.fromhex("0000012301AA")), ("127.0.0.1", port))
            assert peer_frames(bench, 1)[0].can_id == 0x123
            # the network takes datagrams slower than the bus makes them: frames dropped
            real = svc.transport

            class Full:
                def get_write_buffer_size(self):
                    return cnl.WRITE_LIMIT + 1

                def sendto(self, *a):
                    raise AssertionError("sent past the write limit")

                def close(self):
                    real.close()
            bench.loop.call(setattr, svc, "transport", Full())
            out = svc.frames_out
            for i in range(3):
                bench.peer.send(0x110 + i, b"")
            assert _wait(lambda: svc.lost == 3), svc.lost
            assert svc.frames_out == out
            bench.loop.call(setattr, svc, "transport", real)
            # the hub stops: the peer's task ends with its `closed` event
            task = svc.udp.task
            bench.hub.stop()
            assert _wait(lambda: task.done()) and not task.cancelled()
        finally:
            bench.close()
            me.close()
    print("cannelloni UDP: datagrams refused while the bus is detached, flowing again once "
          "attached; frames dropped (counted) while the network does not take them; the "
          "peer's task ends with the hub  OK")


# ---------------------------------------------------------------------------- TCP
def test_tcp_edges():
    port = free_port()
    bench = Bench("cnl-tcp-edge", {"cannelloni": service(port, udp=False, tcp=True, tx=True)},
                  berr_reporting=True)
    with Collect() as log:
        try:
            # a client that leaves before its handshake
            s = connect(port)
            assert read_until(s, lambda b: len(b) >= 12) == cnl.HANDSHAKE
            s.close()
            assert _wait(lambda: log.count("disconnected: no cannelloni handshake") == 1), \
                log.lines
            # error frames a client sends are counted, not sent; its other frames are
            s = connect(port)
            assert read_until(s, lambda b: len(b) >= 12) == cnl.HANDSHAKE
            s.sendall(cnl.HANDSHAKE)
            error = cnl._ID.pack(CAN_ERR_FLAG | 0x004) + b"\x08" + bytes(8)
            s.sendall(error + bytes.fromhex("0000012301AA") + error)
            assert peer_frames(bench, 1)[0].data == b"\xAA"
            assert _wait(lambda: bench.svc("cannelloni").errors == 2)
            assert bench.snapshot()["cannelloni"]["frames_in"] == 1
            assert not closed_soon(s, 0.2)
            s.close()
        finally:
            bench.close()
    print("cannelloni TCP: a client gone before its handshake, error frames from a client "
          "counted and not sent  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_codec_seeded()
    test_codec_mangled()
    test_udp_no_peer()
    test_udp_allowed_and_live_changes()
    test_udp_bus_detached_and_stopped()
    test_tcp_edges()
    print("\nPASS: the cannelloni service at its edges")


if __name__ == "__main__":
    main()
