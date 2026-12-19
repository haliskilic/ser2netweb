"""What the CAN network services share (ser2netweb/can/services/base.py, __init__.py) and
the pcap service (pcap.py), at their edges:

  * a TCP client's life with a protocol written for the test (probe): a greeting that
    fails, input the protocol chokes on or that fails like a lost connection, a write
    refused by the transport, a client that does not read (dropped past WRITE_LIMIT, its
    connection aborted when it can't be closed in time), output that fails either way,
    clean-up that fails, reading held, a kick; each ends the client with its reason in the
    log, its hub session closed, the service still listening;
  * start(): a port no listener can have (an error, not retried), a port another socket
    holds (retried every retry_s, said once, listening once it is free);
  * no hub (the bus starts afresh): new clients refused and counted;
  * submit() without a session, tx results that are not `sent`;
  * ServiceSet.snapshot() before and after apply();
  * pcap: the interface description (CAN FD, from the bus's settings when the adapter
    says nothing), frames lost by a slow reader named as epb_dropcount on the TCP stream
    and in pcapng_stream(), pcapng_stream() ending when still() says no and when the hub
    stops.

On the simulated bus, sockets on 127.0.0.1. Run: python3 tests/can/test_can_services_base.py
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import io
import logging
import os
import re
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tests._server import free_port
from tests.can.test_can_services import (Bench, _wait, closed_soon, connect, read_until, service,
                                         slcan_cmd)
from tests.can.test_can_services_socketcand import Collect

from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats.pcapng import PcapReader
from ser2netweb.can.frame import TxRequest
from ser2netweb.can.services import NAMES, ServiceSet, base
from ser2netweb.can.services import pcap as pcp
from ser2netweb.can.services import slcan as slc

TIMEOUT = 10.0


# ---------------------------------------------------------------------------- probe
class ProbeClient(base.TcpClient):
    """A line protocol for the tests: the client sends one word per segment and waits."""
    want_errors = False

    async def started(self) -> None:
        if self.service.fail_start:
            raise RuntimeError("the greeting failed")
        self.send(b"hello\n")

    async def before_read(self) -> None:
        if self.service.hold_reading:
            self.close("reading held")

    def received(self, data: bytes) -> None:
        word = data.strip()
        if word == b"empty":
            self.send(b"")
            self.send(b"ok\n")
        elif word == b"choke":
            raise ValueError("cannot parse this")
        elif word == b"io":
            raise OSError(5, "Input/output error")
        elif word == b"eof":
            self.writer.write_eof()
            self.send(b"after the end\n")
        elif word == b"flood":
            # a burst of replies in one step of the event loop: past what the kernel takes
            # they wait in the transport (one large write is no test of that: Windows'
            # proactor may hand all of it to the kernel at once, and nothing waits)
            for _ in range(128):
                if self._closing:
                    break
                self.send(b"x" * (64 << 10))
        elif word == b"kick":
            self.kick()

    def frames(self, batch):
        mode = self.service.frames_mode
        if mode == "lost":
            raise ConnectionResetError(104, "Connection reset by peer")
        if mode == "bug":
            raise KeyError("no such key")
        return super().frames(batch)        # (nothing: the base class writes no frames)

    def stopped(self) -> None:
        if self.service.fail_stop:
            raise RuntimeError("the clean-up failed")


class ProbeService(base.TcpService):
    name = "probe"
    client_class = ProbeClient

    def __init__(self, *args, **kw) -> None:
        super().__init__(*args, **kw)
        self.fail_start = self.fail_stop = self.hold_reading = False
        self.frames_mode = ""


def _service_cfg(port, **kw):
    return CanBusConfig.from_dict({"id": "probe0000001", "name": "probe", "adapter": {
        "backend": "sim", "channel": "probe"}, "services": {"slcan": service(port, **kw)}}
    ).services.slcan


def _probe(bench, **kw):
    svc = ProbeService(bench.set, _service_cfg(free_port(), tx=True))
    for k, v in kw.items():
        setattr(svc, k, v)
    bench.loop.run(svc.start())
    assert svc.state == "listening", (svc.state, svc.error)
    return svc


def _greeted(svc):
    s = connect(svc.port)
    assert read_until(s, lambda b: b.endswith(b"\n")) == b"hello\n"
    assert _wait(lambda: svc.clients)
    return s


def _probe_sessions(bench):
    return [x for x in bench.hub.snapshot()["sessions"] if x["kind"] == "probe"]


def _gone(bench, svc, log, reason, times=1):
    """The client went with `reason` (in the log: the `times`-th client that went so), its
    session closed."""
    assert _wait(lambda: log.count(f"disconnected: {reason}") == times), (reason, log.lines)
    assert _wait(lambda: not svc.clients and not _probe_sessions(bench))


def test_client_endings():
    bench = Bench("svc-probe", {})
    with Collect() as log:
        try:
            svc = _probe(bench)
            # empty replies are not written; a client that keeps talking is served
            s = _greeted(svc)
            s.sendall(b"empty")
            assert read_until(s, lambda b: b.endswith(b"\n")) == b"ok\n"
            assert _probe_sessions(bench)[0]["user"] == "127.0.0.1"
            # input the protocol chokes on: logged with its traceback, the client goes
            s.sendall(b"choke")
            assert closed_soon(s)
            s.close()
            _gone(bench, svc, log, "failed: cannot parse this")
            assert log.count("probe: client 127.0.0.1:") >= 1 and \
                log.count("reading failed") == 1
            # input that fails like the connection
            s = _greeted(svc)
            s.sendall(b"io")
            assert closed_soon(s)
            s.close()
            _gone(bench, svc, log, "connection lost: [Errno 5] Input/output error")
            # a reply the transport refuses (after its end was written)
            s = _greeted(svc)
            s.sendall(b"eof")
            assert closed_soon(s)
            s.close()
            assert _wait(lambda: log.count("disconnected: connection lost: ") == 2), log.lines
            assert _wait(lambda: not svc.clients)
            # kicked
            s = _greeted(svc)
            s.sendall(b"kick")
            assert closed_soon(s)
            s.close()
            _gone(bench, svc, log, "kicked")
            # frames it can't write: like a lost connection, or a bug (logged)
            for mode, reason in (("lost", "connection lost: [Errno 104] Connection reset by "
                                          "peer"),
                                 ("bug", "failed: 'no such key'")):
                svc.frames_mode = mode
                s = _greeted(svc)
                bench.peer.send(0x123, b"\x01")
                assert closed_soon(s), mode
                s.close()
                _gone(bench, svc, log, reason)
            assert log.count("writing failed") == 1
            svc.frames_mode = ""
            # frames the protocol writes nothing for
            s = _greeted(svc)
            bench.peer.send(0x124, b"\x02")
            assert _wait(lambda: svc.clients and svc.clients[0].sink.pending() == 0 and
                         _probe_sessions(bench)[0]["rx_frames"] == 1)
            assert not closed_soon(s, 0.1)
            s.close()
            _gone(bench, svc, log, "closed by the client")
            # the greeting fails: logged, the session closed
            svc.fail_start = True
            s = connect(svc.port)
            assert closed_soon(s)
            s.close()
            assert _wait(lambda: any(re.fullmatch(r"probe: client 127\.0\.0\.1:\d+ failed", x)
                                     for x in log.lines)), log.lines
            assert _wait(lambda: not svc.clients and not _probe_sessions(bench))
            svc.fail_start = False
            # the clean-up fails: logged, the session closed all the same
            svc.fail_stop = True
            s = _greeted(svc)
            s.close()
            _gone(bench, svc, log, "closed by the client", times=2)   # (the second so)
            assert log.count("cleaning up failed") == 1
            svc.fail_stop = False
            # reading held: the client goes
            svc.hold_reading = True
            s = connect(svc.port)
            assert read_until(s, lambda b: b.endswith(b"\n")) == b"hello\n"
            assert closed_soon(s)
            s.close()
            _gone(bench, svc, log, "reading held")
            svc.hold_reading = False
            assert svc.state == "listening" and svc.connections == 10, svc.connections
            bench.loop.run(svc.stop())
            assert svc.state == "stopped" and log.count("probe: stopped") == 1
        finally:
            bench.close()
    print("services: a client's endings (bad input, I/O errors, a refused write, a kick, "
          "frames that fail, a failed greeting or clean-up, reading held) each logged with "
          "its reason, the session closed  OK")


def test_client_that_does_not_read():
    """Replies pile up past WRITE_LIMIT: the client is dropped; its connection can't be
    closed in time (CLOSE_S) and is aborted (Linux: the kernel's buffers are bounded;
    Windows may take what was waiting and close the connection at once)."""
    bench = Bench("svc-probe-slow", {})
    with Collect() as log:
        try:
            svc = _probe(bench)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.settimeout(TIMEOUT)
            s.connect(("127.0.0.1", svc.port))
            assert s.recv(16) == b"hello\n"
            started = time.monotonic()
            s.sendall(b"flood")
            assert _wait(lambda: log.count("disconnected: it does not read what it is sent")
                         == 1), log.lines
            if sys.platform != "win32":
                assert time.monotonic() - started >= base.CLOSE_S * 0.9, "not waited for"
            assert _wait(lambda: not svc.clients and not _probe_sessions(bench))
            # the connection was aborted: reading what came ends in a reset or EOF
            deadline = time.monotonic() + TIMEOUT
            try:
                while s.recv(1 << 20) and time.monotonic() < deadline:
                    pass
            except OSError:           # (a reset; socket.timeout is one too)
                pass
            s.close()
        finally:
            bench.close()
    print("services: a client that does not read is dropped past WRITE_LIMIT, its connection "
          "aborted after CLOSE_S (Linux)  OK")


# ---------------------------------------------------------------------------- start
def test_start_problems():
    bench = Bench("svc-start", {})
    old = slc.SlcanService.retry_s
    slc.SlcanService.retry_s = 0.05
    holder = socket.socket()
    with Collect() as log:
        try:
            # a port no listener can have: an error, not retried
            d = copy.deepcopy(bench.dict)
            d["services"] = {"slcan": service(70000)}
            bench.loop.run(bench.set.apply(CanBusConfig.from_dict(d), bench.hub))
            snap = bench.set.snapshot()["slcan"]
            assert snap["state"] == "error" and "65535" in snap["error"], snap
            assert bench.set.services["slcan"]._retry is None
            assert log.count("slcan: can't listen on 127.0.0.1:70000: ") == 1, log.lines
            # a port another socket holds: said once, retried, taken once free
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            port = holder.getsockname()[1]
            d["services"] = {"slcan": service(port)}
            bench.loop.run(bench.set.apply(CanBusConfig.from_dict(d), bench.hub))
            svc = bench.set.services["slcan"]
            assert svc.state == "error" and svc.error and svc._retry is not None, svc.error
            tries = []
            real = svc.open

            async def counted():
                tries.append(time.monotonic())
                await real()
            bench.loop.call(setattr, svc, "open", counted)
            assert _wait(lambda: len(tries) >= 3), tries
            assert log.count(f"can't listen on 127.0.0.1:{port}") == 1, log.lines
            holder.close()
            assert _wait(lambda: svc.state == "listening"), (svc.state, svc.error)
            assert svc._retry is None and svc.error == "" and svc.hint == ""
            c = connect(port)
            slcan_cmd(c, b"V", b"V1010\r")
            c.close()
            assert log.count(f"slcan: listening on 127.0.0.1:{port}") == 1
        finally:
            holder.close()
            slc.SlcanService.retry_s = old
            bench.close()
    print("services: a port no listener can have (an error, no retries); a port in use "
          "(said once, retried, taken when free)  OK")


def test_no_hub_and_snapshots():
    assert ServiceSet("nobus0000001", logging.getLogger("x")).snapshot() == {}
    bench = Bench("svc-nohub", {"slcan": service(free_port(), tx=True)})
    with Collect() as log:
        try:
            snap = bench.set.snapshot()
            assert set(snap) == set(NAMES) and snap["slcan"]["state"] == "listening", snap
            assert all(snap[n]["state"] == "stopped" for n in NAMES if n != "slcan"), snap
            # the bus starts afresh: no hub for a moment; the listener stays, newcomers are
            # refused and counted
            bench.loop.call(bench.set.detach)
            s = connect(bench.port("slcan"))
            assert closed_soon(s)
            s.close()
            assert bench.svc("slcan").refused == 1
            assert log.count("rejected 127.0.0.1:") == 1 and \
                log.count("the CAN bus is not running") == 1, log.lines
            bench.loop.run(bench.set.apply(copy.deepcopy(bench.cfg), bench.hub))
            s = connect(bench.port("slcan"))
            slcan_cmd(s, b"V", b"V1010\r")
            s.close()
        finally:
            bench.close()
    print("services: snapshots before and after apply(); no hub: newcomers refused  OK")


def test_submit_and_results():
    bench = Bench("svc-submit", {"slcan": service(free_port(), tx=True)})
    try:
        svc = bench.svc("slcan")
        often: list[str] = []
        bench.loop.call(setattr, svc, "log_often", often.append)
        req = TxRequest(0, 0x321, 0, 1, b"\x01", 0, 0)

        async def scenario():
            ep = base.Endpoint(svc, "192.0.2.7", 4000)
            # no session (the bus is gone): refused as stopped, counted
            assert ep.submit([req, req]) == ["stopped", "stopped"]
            assert ep.errors == 2 and svc.errors == 2 and ep.frames_in == 0
            ep.open_session(bench.hub, want_errors=False)
            assert ep.submit([req]) == ["queued"] and ep.frames_in == 1
            ref = next(iter(ep._pending))
            # results: an unknown one is ignored, a frame not sent is an error
            ep.tx_result({"ref": 999, "result": "expired"})
            ep.tx_result({"ref": ref, "result": "failed", "error": "bus-off"})
            ep.tx_result({"ref": ref, "result": "failed"})      # (once only)
            assert ep.errors == 3 and svc.errors == 3
            assert often[-1] == "client 192.0.2.7:4000: a frame was not sent (failed, bus-off)"
            described = ep.describe()
            ep.close_session()
            assert ep.describe()["session"] is None
            return described
        described = bench.loop.run(scenario())
        assert described["peer"] == "192.0.2.7:4000" and described["frames_in"] == 1 and \
            described["errors"] == 3, described
    finally:
        bench.close()
    print("services: submit() without a session refused as stopped; tx results not sent "
          "counted once  OK")


# ---------------------------------------------------------------------------- pcap
def _records(data):
    reader = PcapReader(io.BytesIO(data))
    return [(r.frame.can_id, r.frame.data) for r in reader], reader.dropped


def test_pcap_description():
    bench = Bench("svc-pcap-fd", {"pcap": service(free_port())}, fd=True)
    try:
        text = pcp.describe(bench.hub)
        assert text == "CAN bus svc-pcap-fd on svc-pcap-fd, 125000 bit/s, CAN FD 2000000 " \
                       "bit/s", text
        s = connect(bench.port("pcap"))
        head = read_until(s, lambda b: text.encode() in b)
        assert head.startswith(b"\x0a\x0d\x0d\x0a")
        s.close()
        # the adapter does not say what it runs: the bus's settings
        hub = bench.hub
        real = hub.link
        hub.link = lambda: dataclasses.replace(real(), settings=None, name="")
        try:
            assert pcp.describe(hub) == text
        finally:
            del hub.link
    finally:
        bench.close()
    print("pcap: the interface description with CAN FD, from the adapter or the bus  OK")


def _hold(bench):
    """Holds the services' event loop until the returned event is set."""
    gate = threading.Event()
    bench.loop.loop.call_soon_threadsafe(gate.wait, TIMEOUT)
    return gate


def _session_rx(bench, kind, user=None):
    for x in bench.hub.snapshot()["sessions"]:
        if x["kind"] == kind and (user is None or x["user"] == user):
            return x["rx_frames"]
    return -1


def test_pcap_lost_frames():
    old = base.SINK_FRAMES
    base.SINK_FRAMES = 2
    bench = Bench("svc-pcap-lost", {"pcap": service(free_port())})
    gate = None
    try:
        s = connect(bench.port("pcap"))
        buf = read_until(s, lambda b: len(b) >= 28)
        assert _wait(lambda: _session_rx(bench, "pcap") == 0)
        gate = _hold(bench)
        for i in range(5):
            bench.peer.send(0x200 + i, bytes([i]))
        assert _wait(lambda: _session_rx(bench, "pcap") == 5)
        gate.set()
        deadline = time.monotonic() + TIMEOUT
        while len(_records(buf)[0]) < 2 and time.monotonic() < deadline:
            s.settimeout(0.5)
            try:
                buf += s.recv(65536)
            except socket.timeout:
                pass
        frames, dropped = _records(buf)
        assert frames == [(0x203, b"\x03"), (0x204, b"\x04")] and dropped == 3, (frames, dropped)
        s.close()
        assert _wait(lambda: bench.snapshot()["pcap"]["lost"] == 3)
    finally:
        if gate is not None:
            gate.set()
        base.SINK_FRAMES = old
        bench.close()
    print("pcap on TCP: frames a slow reader lost named in the next packet (epb_dropcount)  OK")


def test_pcapng_stream_endings():
    bench = Bench("svc-pcap-gen", {})
    try:
        chunks: list[bytes] = []
        go_on = [True]
        asked = [0]

        def still():
            asked[0] += 1
            return go_on[0]

        async def read(agen, out):
            async for chunk in agen:
                out.append(chunk)

        agen = pcp.pcapng_stream(bench.hub, user="alice", maxlen=2, still=still, recheck_s=0.05)
        fut = asyncio.run_coroutine_threadsafe(read(agen, chunks), bench.loop.loop)
        assert _wait(lambda: _session_rx(bench, "pcap", "alice") == 0)
        gate = _hold(bench)
        try:
            for i in range(5):
                bench.peer.send(0x300 + i, bytes([i]))
            assert _wait(lambda: _session_rx(bench, "pcap", "alice") == 5)
        finally:
            gate.set()
        assert _wait(lambda: len(_records(b"".join(chunks))[0]) == 2)
        frames, dropped = _records(b"".join(chunks))
        assert frames == [(0x303, b"\x03"), (0x304, b"\x04")] and dropped == 3
        # idle: still() asked every recheck_s; no: the stream ends, its session too
        n = asked[0]
        assert _wait(lambda: asked[0] >= n + 3)
        go_on[0] = False
        fut.result(TIMEOUT)
        assert _session_rx(bench, "pcap", "alice") == -1
        # the hub stops: a stream without still() ends with it
        more: list[bytes] = []
        fut = asyncio.run_coroutine_threadsafe(
            read(pcp.pcapng_stream(bench.hub, user="bob"), more), bench.loop.loop)
        assert _wait(lambda: _session_rx(bench, "pcap", "bob") == 0)
        bench.hub.stop()
        fut.result(TIMEOUT)
        assert _records(b"".join(more)) == ([], 0)
    finally:
        bench.close()
    print("pcapng_stream(): lost frames named, still() asked while idle and obeyed, the "
          "stream ends when the hub stops  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_client_endings()
    test_client_that_does_not_read()
    test_start_problems()
    test_no_hub_and_snapshots()
    test_submit_and_results()
    test_pcap_description()
    test_pcap_lost_frames()
    test_pcapng_stream_endings()
    print("\nPASS: what the CAN network services share, and pcap, at their edges")


if __name__ == "__main__":
    main()
