"""The socketcand service (ser2netweb/can/services/socketcand.py) at its edges, on the
simulated bus with a raw client:

  * the input stream: noise outside < >, a command split over reads, a command too long,
    an empty one, commands before < open >, < open > with the bus gone;
  * every command's syntax errors answered with < error TEXT >, a hub refusal (a period
    below 0.1 ms) answered with its code, muxfilter refused, < open > twice;
  * BCM limits: a cyclic frame added again replaces the old one, at most 256 cyclic
    frames and 256 filters per client; throttle timers cancelled when a subscription is
    replaced, removed or its mode left; 29-bit subscriptions; CAN FD, remote and error
    frames never written in BCM mode;
  * control mode: statistics syntax, statistics end with the mode and when the bus goes;
  * ISO-TP: isotpconf / sendpdu syntax and limits, listen-only connections (no flow
    control from here, sends refused), extended addressing with padding (frames for other
    addresses, empty and unknown ones ignored), a first frame with the 32-bit length
    escape above 4095 bytes answered with an overflow, a transfer that breaks off counted;
    the sending side's flow control cases (WAIT limit, WAIT then CTS with the receiver's or
    our own forced STmin, overflow, a bad status, a first or consecutive frame the hub
    refuses, a frame that expires, a flow control that overtakes the results, stop() in
    the middle) against a stand-in client; transfers longer than a frame's maximum age,
    under a rate limit, in blocks longer than the wait for a flow control, two in a row;
  * the beacon: no bus, no psutil, no network with a broadcast address (said once), a
    failing send counted in the log.

Binds sockets on 127.0.0.1 only. Run: python3 tests/can/test_can_services_socketcand.py
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tests._server import free_port
from tests.can.test_can_services import (Bench, _wait, closed_soon, connect, read_until, service)

from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, Frame)
from ser2netweb.can.services import ServiceSet
from ser2netweb.can.services import socketcand as scd

LOG = logging.getLogger("test_can_services_socketcand")
TIMEOUT = 10.0


class Collect(logging.Handler):
    """The messages of the bench's logger (INFO and up) while attached; not passed on."""

    def __init__(self, name: str = "test_can_services") -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self.logger = logging.getLogger(name)
        self.saved = self.logger.level, self.logger.propagate

    def __enter__(self) -> "Collect":
        self.logger.addHandler(self)
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        return self

    def __exit__(self, *exc) -> None:
        self.logger.removeHandler(self)
        self.logger.setLevel(self.saved[0])
        self.logger.propagate = self.saved[1]

    def emit(self, record) -> None:
        self.lines.append(record.getMessage())

    def count(self, text) -> int:
        return sum(text in line for line in list(self.lines))


def opened(bench, mode=None):
    """A raw client with the bench's bus open (and in `mode`)."""
    s = connect(bench.port("socketcand"))
    assert s.recv(256) == b"< hi >"
    s.sendall(b"< open " + bench.name.encode() + b" >")
    assert s.recv(256) == b"< ok >"
    if mode:
        s.sendall(b"< " + mode.encode() + b" >")
        assert read_until(s, lambda b: b.endswith(b"< ok >")) == b"< ok >"
    return s


def ask(s, text, want=None):
    """Sends a command; its one-line reply."""
    s.sendall(text)
    reply = read_until(s, lambda b: b.endswith(b">"))
    if want is not None:
        assert reply == want, (text, reply)
    return reply


def flush(s):
    """Everything the server sent before the reply to < echo >."""
    s.sendall(b"< echo >")
    return read_until(s, lambda b: b.endswith(b"< echo >"))[:-len(b"< echo >")]


def client_of(bench, index=0):
    assert _wait(lambda: len(bench.svc("socketcand").clients) > index)
    return bench.svc("socketcand").clients[index]


def errors(bench):
    return bench.svc("socketcand").errors


# ---------------------------------------------------------------------------- input
def test_input_stream():
    bench = Bench("scd-input", {"socketcand": service(free_port(), tx=True)})
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        # before < open >: only open (and echo) are known
        ask(s, b"< send 123 1 01 >", b"< error unknown command >")
        ask(s, b"< >", b"< error unknown command >")
        ask(s, b"< echo >", b"< echo >")
        # < open > while the bus is gone (its hub detached, the client not closed yet)
        c = client_of(bench)

        def without_hub():
            hub, bench.set.hub = bench.set.hub, None
            try:
                c.received(b"< open " + bench.name.encode() + b" >")
            finally:
                bench.set.hub = hub
        bench.loop.call(without_hub)
        assert read_until(s, lambda b: b.endswith(b">")) == b"< error could not open bus >"
        assert c.mode == "nobus"
        ask(s, b"< open " + bench.name.upper().encode() + b" >", b"< ok >")   # (any case)
        ask(s, b"< open other >", b"< error a bus is open already >")
        # noise outside < > is dropped; a command split over reads (with noise before it)
        before = errors(bench)
        bench.loop.call(c.received, b"noise without a bracket")
        assert bench.loop.call(lambda: bytes(c._buf)) == b""
        bench.loop.call(c.received, b"junk< ec")
        assert bench.loop.call(lambda: bytes(c._buf)) == b"< ec", "the noise before < goes"
        bench.loop.call(c.received, b"ho >")
        assert read_until(s, lambda b: b.endswith(b">")) == b"< echo >"
        assert errors(bench) == before
        # a command longer than MAX_COMMAND without its end: refused, the rest skipped
        s.sendall(b"< sendpdu " + b"A" * (scd.MAX_COMMAND + 600))
        assert read_until(s, lambda b: b.endswith(b">")) == b"< error command too long >"
        assert flush(s) == b""
        bench.loop.call(c.received, b"<" + b"9" * (scd.MAX_COMMAND + 1))
        assert read_until(s, lambda b: b.endswith(b">")) == b"< error command too long >"
        assert bench.loop.call(lambda: bytes(c._buf)) == b""
        assert errors(bench) == before + 2
        s.close()
    finally:
        bench.close()
    print("socketcand input: noise and split commands, too long, empty, before open, open "
          "without a bus, open twice  OK")


def test_syntax_errors():
    bench = Bench("scd-syntax", {"socketcand": service(free_port(), tx=True)}, fd=True)
    try:
        s = opened(bench)
        before = errors(bench)
        cases = [
            (b"< send 123 >", b"syntax error in send command"),
            (b"< send 123 2 01 >", b"syntax error in send command"),
            (b"< send 123 1 1FF >", b"not a data byte: 1FF"),
            (b"< send 123 1 zz >", b"not a data byte: zz"),
            (b"< send 123 x 01 >", b"not a number: x"),
            (b"< send 123 9 01 >", b"out of range: 9"),
            (b"< send 123 +1 01 >", b"out of range: +1"),
            (b"< send 123456789 0 >", b"not an identifier: 123456789"),
            (b"< add 1 0 123 >", b"syntax error in add command"),
            (b"< add 0 0 123 1 01 >", b"the interval must not be 0"),
            (b"< add 86401 0 123 1 01 >", b"out of range: 86401"),
            (b"< update 123 >", b"syntax error in send command"),
            (b"< delete >", b"syntax error in delete command"),
            (b"< delete 1 2 >", b"syntax error in delete command"),
            (b"< filter 0 0 123 >", b"syntax error in filter command"),
            (b"< subscribe 0 0 >", b"syntax error in subscribe command"),
            (b"< unsubscribe >", b"syntax error in unsubscribe command"),
            (b"< muxfilter 0 0 123 1 FF >", b"muxfilter is not supported"),
            (b"< statistics 100 >", b"unknown command"),       # (control mode's)
            (b"< sendpdu 01 >", b"unknown command"),           # (ISO-TP mode's)
            (b"< frobnicate >", b"unknown command"),
        ]
        for cmd, why in cases:
            ask(s, cmd, b"< error " + why + b" >")
        assert errors(bench) == before + len(cases)
        # a refusal of the hub's (the period below 0.1 ms): its code
        ask(s, b"< add 0 50 123 1 01 >", b"< error bad-request >")
        assert errors(bench) == before + len(cases) + 1
        assert not bench.hub.periodic_list()
        # raw mode: the same refusals with the error frame's form python-can reads
        s.sendall(b"< rawmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        for cmd, why in ((b"< fdsend 123 0 >", b" syntax error in fdsend command >"),
                         (b"< fdsend 123 0 12 00 >", b" syntax error in fdsend command >"),
                         (b"< fdsend 123 0 65 >", b" out of range: 65 >")):
            reply = ask(s, cmd)
            assert reply.startswith(b"< error 000 ") and reply.endswith(why), (cmd, reply)
        reply = ask(s, b"< add 0 1000 123 1 01 >")
        assert reply.startswith(b"< error 000 ") and reply.endswith(b" unknown command >"), reply
        # raw mode has no form for a remote request: not written
        bench.peer.send(0x7FF | CAN_RTR_FLAG, b"", length=2)
        bench.peer.send(0x100, b"\x01")
        line = read_until(s, lambda b: b.endswith(b">"))
        assert line.startswith(b"< frame 100 ") and line.endswith(b" 01 >"), line
        s.close()
    finally:
        bench.close()
    print(f"socketcand: {len(cases)} malformed commands answered with their reasons, a hub "
          "refusal with its code, raw mode's error form  OK")


# ---------------------------------------------------------------------------- BCM
def test_bcm_limits():
    bench = Bench("scd-bcm-lim", {"socketcand": service(free_port(), tx=True)})
    try:
        s = opened(bench)
        # added again: the old job goes, the new one runs
        s.sendall(b"< add 3600 0 123 1 01 >")
        assert _wait(lambda: len(bench.hub.periodic_list()) == 1)
        first = bench.hub.periodic_list()[0]["id"]
        s.sendall(b"< add 3600 0 123 1 02 >")
        assert _wait(lambda: [j["data"] for j in bench.hub.periodic_list()] == ["02"]), \
            bench.hub.periodic_list()
        assert bench.hub.periodic_list()[0]["id"] != first
        # at most JOBS_MAX cyclic frames per client
        s.sendall(b"".join(b"< add 3600 0 %X 0 >" % (0x400 + i) for i in range(scd.JOBS_MAX)))
        assert flush(s) == b"< error at most %d cyclic frames >" % scd.JOBS_MAX
        assert len(bench.hub.periodic_list()) == scd.JOBS_MAX
        assert client_of(bench).describe()["jobs"] == scd.JOBS_MAX
        # updating an identifier without a job changes nothing
        s.sendall(b"< update 7FF 1 09 >")
        assert flush(s) == b""
        # at most RX_OPS_MAX filters and subscriptions
        s.sendall(b"".join(b"< subscribe 0 0 %X >" % i for i in range(scd.RX_OPS_MAX)))
        s.sendall(b"< filter 0 0 7FF 1 FF >")
        assert flush(s) == b"< error at most %d filters >" % scd.RX_OPS_MAX
        assert client_of(bench).describe()["subscriptions"] == scd.RX_OPS_MAX
        # unsubscribing an identifier nobody subscribed changes nothing; leaving BCM mode
        # ends the jobs and filters
        s.sendall(b"< unsubscribe 7FF >")
        assert flush(s) == b""
        s.sendall(b"< controlmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        assert _wait(lambda: not bench.hub.periodic_list())
        d = client_of(bench).describe()
        assert (d["mode"], d["jobs"], d["subscriptions"]) == ("control", 0, 0), d
        s.close()
    finally:
        bench.close()
    print(f"socketcand BCM: a job added again replaced, at most {scd.JOBS_MAX} cyclic frames "
          f"and {scd.RX_OPS_MAX} filters per client, the mode's end clears them  OK")


def test_bcm_throttle_timers():
    bench = Bench("scd-bcm-thr", {"socketcand": service(free_port(), tx=True)}, fd=True)
    try:
        s = opened(bench)
        c = client_of(bench)

        def pending_timer(can_id):
            op = c._rx_ops.get(can_id)
            return op.timer if op is not None else None

        def burst(can_id, *payloads):
            """Frames of can_id from the peer: the first is written at once (its line
            returned), the others wait for the throttle; the timer that holds them."""
            for p in payloads:
                bench.peer.send(can_id, p)
            line = read_until(s, lambda b: b.endswith(b">"))
            assert _wait(lambda: bench.loop.call(pending_timer, can_id) is not None)
            return line, bench.loop.call(pending_timer, can_id)

        s.sendall(b"< subscribe 5 0 200 >")
        assert flush(s) == b""
        line, timer = burst(0x200, b"\x01", b"\x02")
        assert line.startswith(b"< frame 200 ") and line.endswith(b" 01 >"), line
        # subscribed again: the held frame's timer is cancelled, the new one starts afresh
        s.sendall(b"< subscribe 5 0 200 >")
        assert flush(s) == b""
        assert timer.cancelled()
        line, timer = burst(0x200, b"\x03", b"\x04")
        assert line.endswith(b" 03 >"), line
        # unsubscribed with a frame held: cancelled too
        s.sendall(b"< unsubscribe 200 >")
        assert flush(s) == b""
        assert timer.cancelled() and bench.loop.call(lambda: 0x200 not in c._rx_ops)
        # a 29-bit subscription (exact filter on the 29-bit identifier)
        s.sendall(b"< subscribe 5 0 1ABCDEF0 >")
        assert flush(s) == b""
        bench.peer.send(0x0BCDEF0 | CAN_EFF_FLAG, b"\x00")     # (another 29-bit one)
        line, timer = burst(0x1ABCDEF0 | CAN_EFF_FLAG, b"\x05", b"\x06")
        assert line.startswith(b"< frame 1ABCDEF0 ") and line.endswith(b" 05 >"), line
        filters = [x["filters"] for x in bench.hub.snapshot()["sessions"]
                   if x["kind"] == "socketcand"][0]
        assert filters == [[0x1ABCDEF0 | CAN_EFF_FLAG,
                            CAN_EFF_FLAG | CAN_RTR_FLAG | 0x1FFFFFFF]], filters
        # leaving the mode with a frame held: cancelled
        s.sendall(b"< rawmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        assert timer.cancelled()
        s.sendall(b"< bcmmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        # a CAN FD frame of a subscribed identifier is not written in BCM mode, nor (given
        # to it directly) a remote request, an error frame or an identifier nobody wants
        s.sendall(b"< subscribe 0 0 300 >")
        assert flush(s) == b""
        bench.peer.send(0x300, bytes(12), flags=F_FD | F_BRS)
        bench.peer.send(0x300, b"\x07")
        line = read_until(s, lambda b: b.endswith(b">"))
        assert line.startswith(b"< frame 300 ") and line.endswith(b" 07 >"), line
        out = c.frames_out
        odd = [Frame(1, 0, 0, 0x300 | CAN_RTR_FLAG, 0, 0, b"", 0),
               Frame(2, 0, 0, CAN_ERR_FLAG | 0x300, 0, 8, bytes(8), 0),
               Frame(3, 0, 0, 0x301, 0, 1, b"\x01", 0)]
        assert bench.loop.call(c.frames, odd) == b""
        assert c.frames_out == out
        s.close()
    finally:
        bench.close()
    print("socketcand BCM: throttle timers cancelled when a subscription is replaced, removed "
          "or its mode left; 29-bit subscriptions; CAN FD, remote, error frames not written  OK")


# ---------------------------------------------------------------------------- control
def test_control_mode():
    bench = Bench("scd-ctl", {"socketcand": service(free_port(), tx=True)})
    try:
        s = opened(bench, "controlmode")
        c = client_of(bench)
        ask(s, b"< statistics >", b"< error syntax error in statistics command >")
        ask(s, b"< statistics 1 2 >", b"< error syntax error in statistics command >")
        ask(s, b"< statistics 86400001 >", b"< error out of range: 86400001 >")
        # a statistics task ends when the mode is left
        s.sendall(b"< statistics 100 >")
        assert read_until(s, lambda b: b.endswith(b">"), timeout=3).startswith(b"< stat ")
        task = bench.loop.call(lambda: c._stats_task)
        s.sendall(b"< rawmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        assert _wait(lambda: task.done()) and task.cancelled()
        assert bench.loop.call(lambda: c._stats_task) is None
        # ... and by itself when the bus goes away under it
        s.sendall(b"< controlmode >< statistics 100 >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        task = bench.loop.call(lambda: c._stats_task)
        hub = bench.set.hub
        bench.loop.call(setattr, bench.set, "hub", None)
        try:
            assert _wait(lambda: task.done(), 3)
            assert not task.cancelled() and task.result() is None
        finally:
            bench.loop.call(setattr, bench.set, "hub", hub)
        s.close()
    finally:
        bench.close()
    print("socketcand control mode: statistics syntax and range, its task ends with the "
          "mode and when the bus goes  OK")


# ---------------------------------------------------------------------------- ISO-TP
class Peer:
    """The far end of the ISO-TP tests on the simulated bus: records what it gets on
    `rx_id`; answers first frames with `answer` (bytes, or None)."""

    def __init__(self, rx_id=0x7E0, tx_id=0x7E8) -> None:
        self.rx_id, self.tx_id = rx_id, tx_id
        self.answer = None
        self.got: list[bytes] = []

    def on_frame(self, node, raw) -> None:
        if raw.can_id != self.rx_id:
            return
        self.got.append(bytes(raw.data))
        body = raw.data[1:] if self.answer is not None and self.answer[:1] == b"\xF1" \
            else raw.data
        if self.answer is not None and body and body[0] >> 4 == 1:
            node.send(self.tx_id, self.answer)


def test_isotp_service():
    peer = Peer()
    bench = Bench("scd-iso-edge", {"socketcand": service(free_port(), tx=True)},
                  on_frame=peer.on_frame)
    try:
        s = opened(bench, "isotpmode")
        for cmd, why in (
                (b"< sendpdu 01 >", b"no isotpconf yet"),
                (b"< isotpconf 7E0 7E8 0 0 >", b"syntax error in isotpconf command"),
                (b"< isotpconf 7E0 7E8 4 0 0 >", b"syntax error in isotpconf command"),
                (b"< isotpconf 7E0 7E8 8 0 0 0 0 >", b"syntax error in isotpconf command"),
                (b"< isotpconf 7E0 7E8 2 0 0 0 0 0 >", b"syntax error in isotpconf command"),
                (b"< isotpconf 7E0 7E8 200 0 0 0 0 0 0 >", b"syntax error in isotpconf command"),
                (b"< isotpconf 7E0 7E8 0 256 0 >", b"out of range: 256")):
            ask(s, cmd, b"< error " + why + b" >")
        # listen only: no sends, and a first frame from the other end gets no flow control
        # from here (the other end's flow control comes from somebody else)
        s.sendall(b"< isotpconf 7E0 7E8 1 0 0 >")
        ask(s, b"< sendpdu 01 >", b"< error sendpdu: the connection only listens >")
        pdu = bytes(range(0x50, 0x50 + 10))
        bench.peer.send(0x7E8, b"\x10\x0a" + pdu[:6])
        bench.peer.send(0x7E8, b"\x21" + pdu[6:])
        line = read_until(s, lambda b: b.endswith(b">"))
        assert line.split()[1] == b"pdu" and line.split()[3] == pdu.hex().upper().encode(), line
        assert not peer.got, "flow control from a listening connection"
        # extended addressing (our address F1 both ways) with padding (AA)
        s.sendall(b"< isotpconf 7E0 7E8 6 0 0 0 AA 0 F1 >")
        assert flush(s) == b""
        s.sendall(b"< sendpdu 0102 >")
        assert _wait(lambda: peer.got) and peer.got[-1] == bytes.fromhex("F1020102AAAAAAAA"), \
            peer.got
        before = errors(bench)
        for data in (b"\xF2\x01\x55",           # another address
                     b"\xF1",                   # the address alone
                     b"\xF1\x41\x00",           # no ISO-TP frame kind
                     b"",                       # nothing
                     b"\xF1\x02\xAB\xCD"):      # a single frame for us
            bench.peer.send(0x7E8, data)
        line = read_until(s, lambda b: b.endswith(b">"))
        assert line.split()[1] == b"pdu" and line.split()[3] == b"ABCD", line
        assert flush(s) == b"" and errors(bench) == before
        # a multi-frame PDU with addressing: the first frame carries 5 bytes
        peer.answer = b"\xF1\x30\x00\x00"
        n = len(peer.got)
        s.sendall(b"< sendpdu " + bytes(range(1, 13)).hex().encode() + b" >")
        assert _wait(lambda: len(peer.got) >= n + 3), peer.got
        assert peer.got[n:] == [bytes.fromhex("F1100C0102030405"),
                                bytes.fromhex("F121060708090A0B"),
                                bytes.fromhex("F1220CAAAAAAAAAA")], peer.got[n:]
        peer.answer = None
        # a first frame with the 32-bit length escape, past 4095 bytes: overflow from
        # here, the PDU counted as broken
        s.sendall(b"< isotpconf 7E0 7E8 0 4 0 >")
        assert flush(s) == b""
        got = len(peer.got)
        before = errors(bench)
        bench.peer.send(0x7E8, b"\x10\x00\x00\x00\x10\x00\x01\x02")
        assert _wait(lambda: len(peer.got) > got), peer.got
        assert peer.got[got] == b"\x32\x04\x00", peer.got
        assert _wait(lambda: errors(bench) == before + 1)
        # a transfer that breaks off (no consecutive frame after our flow control): the
        # PDU is given up after N_Cr and counted
        bench.peer.send(0x7E8, b"\x10\x14" + bytes(6))
        assert _wait(lambda: len(peer.got) > got + 1) and peer.got[got + 1] == b"\x30\x04\x00"
        assert _wait(lambda: errors(bench) == before + 2, 5), errors(bench)
        assert flush(s) == b"", "a broken PDU was written"
        # sendpdu: at most 4095 bytes, an even number of hex digits
        ask(s, b"< sendpdu " + b"00" * (scd.ISOTP_MAX + 1) + b" >",
            b"< error sendpdu: at most 4095 bytes >")
        ask(s, b"< sendpdu 0 >", b"< error sendpdu: not an even number of hex digits >")
        ask(s, b"< sendpdu 01 02 >", b"< error sendpdu: not an even number of hex digits >")
        # the peer answers our first frame with an overflow, then with a bad status
        for answer, why in ((b"\x32\x00\x00", b"isotp: the receiver has no room for the PDU"),
                            (b"\x35\x00\x00", b"isotp: bad flow control")):
            peer.answer = answer
            ask(s, b"< sendpdu " + bytes(20).hex().encode() + b" >", b"< error " + why + b" >")
        peer.answer = None
        # leaving the mode ends the connection (its frames are no longer taken)
        c = client_of(bench)
        iso = bench.loop.call(lambda: c._isotp)
        s.sendall(b"< rawmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        assert bench.loop.call(lambda: c._isotp) is None and iso._expiry is None
        s.close()
    finally:
        bench.close()
    print("socketcand ISO-TP: syntax and limits, listen only, extended addressing with "
          "padding, a 32-bit length escape overflowed, a broken transfer counted, the peer's "
          "overflow and bad flow control answered  OK")


def test_isotp_refused_by_bus():
    bench = Bench("scd-iso-ro", {"socketcand": service(free_port())})     # tx off
    try:
        s = opened(bench, "isotpmode")
        s.sendall(b"< isotpconf 7E0 7E8 0 0 0 >")
        ask(s, b"< sendpdu 0102 >", b"< error not-allowed >")
        ask(s, b"< sendpdu " + bytes(20).hex().encode() + b" >", b"< error not-allowed >")
        assert not bench.peer.frames()
        s.close()
    finally:
        bench.close()
    print("socketcand ISO-TP: single and first frames refused by the bus answered  OK")


class Receiver:
    """An ISO-TP receiver on the simulated bus with a block size and an STmin (ms)."""

    def __init__(self, bs: int, stmin: int) -> None:
        self.bs, self.stmin = bs, stmin
        self.pdus: list[bytes] = []
        self.data, self.need, self.cfs = b"", 0, 0

    def on_frame(self, node, raw) -> None:
        d = bytes(raw.data)
        if raw.can_id != 0x7E0 or not d:
            return
        if d[0] >> 4 == 0:
            self.pdus.append(d[1:1 + d[0]])
            return
        if d[0] >> 4 == 1:
            self.need = ((d[0] & 15) << 8) | d[1]
            self.data, self.cfs = d[2:], 0
        elif d[0] >> 4 == 2 and self.need:
            self.data += d[1:]
            self.cfs += 1
            if len(self.data) >= self.need:
                self.pdus.append(self.data[:self.need])
                self.need = 0
                return
            if not self.bs or self.cfs % self.bs:
                return
        else:
            return
        node.send(0x7E8, bytes([0x30, self.bs, self.stmin]))


def test_isotp_long_transfers():
    """Transfers that take longer than a frame may wait in the hub, more frames than the
    rate limit takes at once (also with no gap asked for, and the PDUs after them), blocks
    that take longer than N_Bs, two PDUs in a row."""
    old = scd.N_BS_S
    scd.N_BS_S = 0.5
    try:
        for label, bs, stmin, tx, sizes in (
                ("longer than max_age_ms", 0, 20, {"max_age_ms": 200}, (300,)),
                ("under a rate limit", 0, 60, {"rate_limit": 20}, (200,)),
                ("above the rate limit", 0, 0, {"rate_limit": 40}, (500, 5, 40)),
                ("above the rate limit, in blocks", 8, 0, {"rate_limit": 40}, (400,)),
                ("blocks longer than N_Bs", 8, 100, {}, (110,)),
                ("two in a row", 0, 40, {}, (150, 30))):
            peer = Receiver(bs, stmin)
            bench = Bench("scd-iso-long", {"socketcand": service(free_port(), tx=True)},
                          on_frame=peer.on_frame)
            try:
                bench.dict["tx"].update(tx)
                bench.reconfigure()
                s = opened(bench, "isotpmode")
                s.sendall(b"< isotpconf 7E0 7E8 0 0 0 >")
                pdus = [bytes(i & 0xFF for i in range(n)) for n in sizes]
                for pdu in pdus:
                    s.sendall(b"< sendpdu " + pdu.hex().encode() + b" >")
                assert _wait(lambda: len(peer.pdus) == len(pdus), 20), \
                    (label, "arrived", len(peer.pdus), "of the open one", len(peer.data),
                     flush(s))
                assert peer.pdus == pdus, label
                assert flush(s) == b"" and errors(bench) == 0, (label, errors(bench))
                s.close()
            finally:
                bench.close()
    finally:
        scd.N_BS_S = old
    print("socketcand ISO-TP: transfers longer than tx.max_age_ms, under and above "
          "tx.rate_limit, in blocks longer than N_Bs and two in a row arrive  OK")


class StandIn:
    """What _IsoTp uses of its client: submit() answers from `codes` (a list per call;
    'queued' when empty); each frame queued gets its result from `results` ("sent" when
    empty) on the loop's next turn, once `iso` is set."""

    def __init__(self) -> None:
        self.iso = None
        self.last_ref = 0
        self.results: list[str] = []
        self.held: list[int] | None = None      # (a list: the results wait for the test)
        self.closing = False
        self.peer = "10.0.0.9:4000"
        self.calls: list[list] = []
        self.codes: list[list[str]] = []
        self.replies: list[str] = []
        self.errors = 0
        self.logged: list[str] = []
        self.service = types.SimpleNamespace(log_often=self.logged.append)
        self.out = 0
        self.sent: list[bytes] = []

    def rate_limit(self):
        return 0

    def submit(self, reqs, again=""):
        self.calls.append(list(reqs))
        codes = self.codes.pop(0) if self.codes else ["queued"] * len(reqs)
        for code in codes:
            self.last_ref += 1
            if code != "queued":
                continue
            if self.held is not None:
                self.held.append(self.last_ref)
            else:
                asyncio.get_running_loop().call_soon(self.result, self.last_ref)
        return codes

    def result(self, ref):
        self.iso.on_tx({"ref": ref, "result": self.results.pop(0) if self.results else "sent"})

    def max_age_ns(self):
        return 50_000_000

    def error_seen(self, count=1):
        self.errors += count

    def reply_error(self, text):
        self.replies.append(text)

    def count_out(self, n):
        self.out += n

    def send(self, data):
        self.sent.append(data)


def fc(status, bs=0, stmin=0, can_id=0x7E8):
    data = bytes([0x30 | status, bs, stmin])
    return Frame(1, time.time_ns(), 0, can_id, 0, len(data), data, 0)


async def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.001)


def _isotp(client, flags=0, stmin=0):
    client.iso = scd._IsoTp(client, 0x7E0, 0x7E8, flags, 0, stmin, 0, scd.ISOTP_PAD, 0, 0)
    return client.iso


def test_isotp_flow_control_cases():
    async def armed(iso):
        await _until(lambda: iso._fc is not None and not iso._fc.done())

    async def main():
        pdu = bytes(range(20))          # a first frame and two consecutive frames
        # WAIT past WAITS_MAX in a row: given up
        c = StandIn()
        iso = _isotp(c)
        iso.send(pdu)
        for _ in range(scd.WAITS_MAX + 1):
            await armed(iso)
            iso.on_frame(fc(1))
        await _until(lambda: c.replies)
        assert c.replies == ["isotp: the receiver keeps waiting"] and c.errors == 1, c.replies
        assert len(c.calls) == 1 and c.calls[0][0].data[:2] == b"\x10\x14"
        assert any("keeps waiting" in x for x in c.logged), c.logged
        # WAIT, then clear to send with block size 0 and STmin 0xF5 (500 us)
        c = StandIn()
        iso = _isotp(c)
        iso.send(pdu)
        await armed(iso)
        iso.on_frame(fc(1))
        await armed(iso)
        iso.on_frame(Frame(1, 0, 0, 0x7E9, 0, 3, b"\x30\x00\x00", 0))   # (another id)
        iso.on_frame(Frame(1, 0, 0, 0x7E8 | CAN_RTR_FLAG, 0, 0, b"", 0))
        assert not iso._fc.done()
        iso.on_frame(fc(0, 0, 0xF5))
        await _until(lambda: iso._task is None)
        assert not c.replies, c.replies
        cfs = c.calls[1]
        assert [r.data[0] for r in cfs] == [0x21, 0x22] and all(r.gap_ns == 500_000 for r in cfs)
        assert b"".join(r.data[1:] for r in cfs)[:14] == pdu[6:], cfs
        # our own STmin forced (ISOTP_FORCE_TXSTMIN): 5 ms whatever the receiver says
        c = StandIn()
        iso = _isotp(c, scd.ISOTP_FORCE_TXSTMIN, stmin=5)
        iso.send(pdu)
        await armed(iso)
        iso.on_frame(fc(0, 0, 0))
        await _until(lambda: iso._task is None)
        assert [r.gap_ns for r in c.calls[1]] == [5_000_000, 5_000_000], c.calls
        # the first frame refused by the hub
        c = StandIn()
        c.codes = [["rate-limited"]]
        iso = _isotp(c)
        iso.send(pdu)
        await _until(lambda: iso._task is None)
        assert c.replies == ["rate-limited"] and len(c.calls) == 1, c.replies
        # a consecutive frame refused
        c = StandIn()
        c.codes = [["queued"], ["queued", "locked"]]
        iso = _isotp(c)
        iso.send(pdu)
        await armed(iso)
        iso.on_frame(fc(0))
        await _until(lambda: iso._task is None)
        assert c.replies == ["locked"], c.replies
        # a consecutive frame that is not sent: the transfer ends, the client is told
        c = StandIn()
        c.results = ["sent", "expired"]
        iso = _isotp(c)
        iso.send(bytes(500))
        await armed(iso)
        iso.on_frame(fc(0, 0, 20))
        await _until(lambda: iso._task is None)
        assert c.replies == ["isotp: a frame was not sent (expired)"], c.replies
        assert c.errors == 1 and len(c.calls) == 2 and len(c.calls[1]) == 2, \
            ("handed over ahead of the results", [len(x) for x in c.calls])
        # no result at all (nobody acknowledges): given up, not waited for without end
        c = StandIn()
        c.held = []
        iso = _isotp(c)
        old, scd.N_BS_S = scd.N_BS_S, 0.05
        try:
            iso.send(pdu)
            await _until(lambda: iso._task is None)
        finally:
            scd.N_BS_S = old
        assert c.replies == ["isotp: a frame was not sent in time"], c.replies
        # flow controls (WAIT, then CTS) that come before the first frame's result
        c = StandIn()
        c.held = []
        iso = _isotp(c)
        iso.send(pdu)
        await _until(lambda: c.held)
        iso.on_frame(fc(1))
        iso.on_frame(fc(0))
        held, c.held = c.held, None
        c.result(held[0])
        await _until(lambda: iso._task is None)
        assert not c.replies and len(c.calls) == 2, (c.replies, len(c.calls))
        # stop() while a transfer waits for its flow control: the task ends, the queue
        # goes, the client's input may go on
        c = StandIn()
        iso = _isotp(c)
        iso.send(pdu)
        iso.send(pdu)
        await armed(iso)
        task = iso._task
        iso.stop()
        await _until(task.done)   # (Python before 3.12: wait_for takes a few steps to end)
        assert task.cancelled() or task.done()
        assert iso._task is None and not iso.queue and iso._room.is_set()
        await asyncio.wait_for(iso.room(), 1)
        assert not c.replies
    asyncio.run(main())
    print("socketcand ISO-TP sending: the WAIT limit, WAIT then CTS (STmin 500 us, our own "
          "forced STmin), first / consecutive frames refused or not sent, flow controls "
          "ahead of the results, stop() mid-transfer  OK")


# ---------------------------------------------------------------------------- beacon
def test_beacon_edges():
    # the announcement without a bus; a bus name with spaces is not announced as such
    owner = ServiceSet("beacon000001", LOG)
    cfg = CanBusConfig.from_dict({"id": "beacon000001", "name": "the lab bus",
                                  "adapter": {"backend": "sim", "channel": "simcan7"},
                                  "services": {"socketcand": service(29536)}})
    svc = scd.SocketcandService(owner, cfg.services.socketcand)
    assert svc.beacon_text("10.0.0.1") == b""
    owner.bus = cfg
    text = svc.beacon_text("10.0.0.1").decode()
    assert "<URL>can://10.0.0.1:29536</URL>" in text and '<Bus name="simcan7"/>' in text, text
    # no psutil: no networks to announce on
    saved = sys.modules.get("psutil")
    sys.modules["psutil"] = None
    try:
        assert svc.beacon_targets() == []
    finally:
        if saved is None:
            del sys.modules["psutil"]
        else:
            sys.modules["psutil"] = saved
    # on 127.0.0.1 (no broadcast address): said once; a failing send is logged
    old = scd.SocketcandService.beacon_s
    scd.SocketcandService.beacon_s = 0.02
    with Collect() as collect:
        bench = Bench("scd-beacon-lo", {"socketcand": service(free_port(), beacon=True)})
        try:
            assert _wait(lambda: collect.count("the beacon is not sent") == 1), collect.lines
            asked = threading.Event()

            def targets():
                asked.set()
                return [("10.0.0.1", "::1")]        # (an IPv6 address on an IPv4 socket)
            bench.loop.call(setattr, bench.svc("socketcand"), "beacon_targets", targets)
            assert asked.wait(TIMEOUT)
            assert _wait(lambda: collect.count("the beacon to ::1 failed") >= 1), collect.lines
            snap = bench.snapshot()["socketcand"]
            assert snap["beacon"] is True and snap["beacons"] == 0, snap
            assert collect.count("the beacon is not sent") == 1, "said once"
        finally:
            bench.close()
            scd.SocketcandService.beacon_s = old
    print("socketcand beacon: none without a bus, no psutil, no broadcast network (said "
          "once), a failing send logged  OK")


def test_bus_switched_off_under_a_client():
    """The bus stops while a client is connected (its hub's sessions end): the client is
    closed with that reason; the service keeps listening and refuses newcomers until a
    hub is there again."""
    bench = Bench("scd-hubstop", {"socketcand": service(free_port(), tx=True)})
    collect = Collect().__enter__()
    try:
        s = opened(bench, "rawmode")
        bench.hub.stop()
        assert closed_soon(s), "the client stays after its bus stopped"
        s.close()
        assert _wait(lambda: collect.count("disconnected: the CAN bus stopped") == 1), \
            collect.lines
        # the services without a hub: listening, refusing
        bench.loop.run(bench.set.apply(copy.deepcopy(bench.cfg), None))
        assert bench.snapshot()["socketcand"]["state"] == "stopped"
        assert bench.set.snapshot()["socketcand"]["state"] == "stopped"
    finally:
        collect.__exit__()
        bench.close()
    print("socketcand: a client of a bus that stops is closed with the reason  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_input_stream()
    test_syntax_errors()
    test_bcm_limits()
    test_bcm_throttle_timers()
    test_control_mode()
    test_isotp_service()
    test_isotp_refused_by_bus()
    test_isotp_flow_control_cases()
    test_isotp_long_transfers()
    test_beacon_edges()
    test_bus_switched_off_under_a_client()
    print("\nPASS: the socketcand service at its edges")


if __name__ == "__main__":
    main()
