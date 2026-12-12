"""What the serial and network lines record into the traffic history (issue #191, the
capture points of engine/bridge.py and engine/serial_link.py; history/capture.py).

Checked, each with a stand-in serial device (tests/_device.py) and a history store of its
own:
  * a TCP client (raw) is a session: kind, peer, may_write; what it sends is TO_DEVICE in
    its name, what the device sends FROM_DEVICE of session 0, its close says why and how
    many bytes went each way; the port's open and close are LINE_EVENTs;
  * telnet: what reaches the device is recorded unescaped, and a client's BREAK is a
    LINE_EVENT in its name; RFC 2217: a client's setting change is a LINE_EVENT in its
    name (setting, value, what it was);
  * refusals (allow-list, max connections) are LINE_EVENTs, the same one again within a
    minute only counted; a kick names the session kicked, whose close says why;
  * a connect-out link is a session (connect-out, the target); a UDP sender is one (udp),
    closed when the mapping stops; a serial<->serial bridge records PAIR A>B / B>A;
  * a port that can't be opened is a port-error once (not at every retry), a port that
    goes away a port-error with lost=true;
  * MQTT writes (<base_topic>/tx) are a session of kind mqtt, a refused one a LINE_EVENT;
  * openstr and the poll string are TO_DEVICE of session 0 (ser2netweb itself).

Run: python3 tests/test_history_capture.py
"""
import asyncio
import contextlib
import os
import shutil
import socket
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from _device import FakeDevice, _fast_pause, until
from _server import free_port, free_udp_port

from ser2netweb.config import MappingConfig
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.engine.bridge import MappingRunner
from ser2netweb.history import capture
from ser2netweb.history import records as R
from ser2netweb.history.manager import Line
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

MB = 1024 * 1024


class Hist:
    """A history store of its own and the Line a runner records into."""

    def __init__(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="s2n_hist_cap_")
        self.folder = os.path.join(self.dir, "m-test")
        self.pool = WriterPool()
        self.store = HistoryStore(self.folder, "m-test", limit=16 * MB, pool=self.pool)
        self.line = Line("m-test")
        self.line.store = self.store

    def events(self) -> list:
        """Everything recorded so far (written first)."""
        self.store.flush().result(10)
        with HistoryReader(self.folder) as r:
            return [e for e in r.iter_events() if e.type != R.SNAPSHOT]

    def close(self) -> None:
        self.store.close()
        self.pool.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


def of(events, rtype, **attrs):
    return [e for e in events if e.type == rtype
            and all(e.attrs.get(k) == v for k, v in attrs.items())]


def line_events(events, what):
    return [e for e in events if e.type == R.LINE_EVENT and e.attrs.get("what") == what]


def mapping(port: int, **net) -> MappingConfig:
    return MappingConfig.from_dict({
        "name": "hist", "enabled": True, "serial": {"port": "/dev/s2n-hist-cap"},
        "network": {"bind_ip": "127.0.0.1", "port": port, **net}})


@contextlib.asynccontextmanager
async def running(m: MappingConfig, device, hist: Hist, wait_open: bool = True):
    runner = MappingRunner(m, logger=lambda _msg: None, history=hist.line)
    with mock.patch.object(serial_io, "open_serial", device.open), \
            mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
        await runner.start()
        try:
            if wait_open:
                await until(lambda: runner._link.is_open and device.is_open)
            yield runner
        finally:
            await asyncio.wait_for(runner.stop(), 15)


async def read_exactly(reader, n: int, timeout: float = 5.0) -> bytes:
    return await asyncio.wait_for(reader.readexactly(n), timeout)


async def until_closed(reader, timeout: float = 5.0) -> bytes:
    """What comes until the connection closes (b"" for a close, also for a reset: an
    aborted connection reads as a reset on Windows)."""
    try:
        return await asyncio.wait_for(reader.read(), timeout)
    except ConnectionError:
        return b""


def port_of(runner) -> int:
    return runner._server.sockets[0].getsockname()[1]


# ---------------------------------------------------------------------------- TCP raw
async def t_raw() -> None:
    hist, device = Hist(), await FakeDevice().start()
    try:
        async with running(mapping(free_port()), device, hist) as runner:
            r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)
            w.write(b"hello\r\n")
            await w.drain()
            await until(lambda: bytes(device.heard) == b"hello\r\n")
            device.say(b"world")
            assert await read_exactly(r, 5) == b"world"
            w.close()
            await until(lambda: runner.status.client_count == 0)
        evs = hist.events()
        opened = of(evs, R.SESSION_OPEN, kind="raw")
        assert len(opened) == 1, evs
        sid = opened[0].sid
        a = opened[0].attrs
        assert a["peer"].startswith("127.0.0.1:") and a["may_write"] is True, a
        assert a["protocol"] == "raw" and a["user"] == "" and a["tls_subject"] == "", a
        to = [e for e in evs if e.type == R.TO_DEVICE]
        assert [(e.sid, e.data) for e in to] == [(sid, b"hello\r\n")], to
        frm = [e for e in evs if e.type == R.FROM_DEVICE]
        assert [(e.sid, e.data) for e in frm] == [(0, b"world")], frm
        closed = of(evs, R.SESSION_CLOSE)
        assert len(closed) == 1 and closed[0].sid == sid, closed
        c = closed[0].attrs
        assert c["reason"] == "closed by peer" and c["bytes_in"] == 7 and \
            c["bytes_out"] == 5, c
        names = [e.attrs["what"] for e in evs if e.type == R.LINE_EVENT]
        assert names[0] == "port-open" and names[-1] == "port-close", names
        assert line_events(evs, "port-open")[0].attrs["device"] == "/dev/s2n-hist-cap"
        print("raw: a session with its peer, data in its name, close with counts  OK")
    finally:
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- telnet
async def t_telnet_break() -> None:
    hist, device = Hist(), await FakeDevice().start()
    try:
        async with running(mapping(free_port(), protocol="telnet"), device, hist) as runner:
            r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)
            w.write(b"a\xff\xffb")          # an escaped IAC: one 0xFF for the device
            await w.drain()
            await until(lambda: bytes(device.heard) == b"a\xffb")
            w.write(b"\xff\xf3")             # IAC BRK
            await w.drain()
            hist.store.flush().result(5)
            await until(lambda: line_events(hist.events(), "break"))
            w.close()
            await until(lambda: runner.status.client_count == 0)
        evs = hist.events()
        sid = of(evs, R.SESSION_OPEN, kind="telnet")[0].sid
        assert [e.data for e in evs if e.type == R.TO_DEVICE] == [b"a\xffb"], evs
        brk = line_events(evs, "break")
        assert len(brk) == 1 and brk[0].sid == sid and brk[0].attrs["ms"] == 250, brk
        print("telnet: unescaped bytes, a BREAK in the client's name  OK")
    finally:
        await device.close()
        hist.close()


async def t_rfc2217_setting() -> None:
    hist, device = Hist(), await FakeDevice().start()
    try:
        async with running(mapping(free_port(), protocol="rfc2217"), device, hist) as runner:
            r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)
            # IAC SB COM-PORT-OPTION SET-BAUDRATE 19200 IAC SE
            w.write(b"\xff\xfa\x2c\x01\x00\x00\x4b\x00\xff\xf0")
            await w.drain()
            await until(lambda: line_events(hist.events(), "serial-setting"))
            w.close()
            await until(lambda: runner.status.client_count == 0)
        evs = hist.events()
        sid = of(evs, R.SESSION_OPEN, kind="rfc2217")[0].sid
        changed = line_events(evs, "serial-setting")
        assert len(changed) == 1 and changed[0].sid == sid, changed
        a = changed[0].attrs
        assert a["setting"] == "baudrate" and a["value"] == 19200 and a["was"] == 9600, a
        print("rfc2217: a client's setting change, in its name  OK")
    finally:
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- refusals
async def t_refusals_kicks() -> None:
    hist, device = Hist(), await FakeDevice().start()
    try:
        m = mapping(free_port(), allowed_client_ips=["10.9.9.9"])
        async with running(m, device, hist) as runner:
            for _ in range(3):
                r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
                assert await until_closed(r) == b""  # closed at once
                w.close()
        evs = hist.events()
        refused = line_events(evs, "refused")
        assert len(refused) == 1 and refused[0].attrs["why"] == "allow-list", refused
        assert not of(evs, R.SESSION_OPEN), evs
        print("refused by the allow-list: one event a minute per address  OK")
    finally:
        await device.close()
        hist.close()

    hist, device = Hist(), await FakeDevice().start()
    try:
        async with running(mapping(free_port(), max_connections=1), device, hist) as runner:
            r1, w1 = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)
            r2, w2 = await asyncio.open_connection("127.0.0.1", port_of(runner))
            assert b"Busy" in await asyncio.wait_for(r2.read(), 5)
            w2.close()
            w1.close()
            await until(lambda: runner.status.client_count == 0)
        refused = line_events(hist.events(), "refused")
        assert [e.attrs["why"] for e in refused] == ["max-connections"], refused
        print("refused at max connections  OK")
    finally:
        await device.close()
        hist.close()

    hist, device = Hist(), await FakeDevice().start()
    try:
        m = mapping(free_port(), max_connections=1, kick_old_user=True)
        async with running(m, device, hist) as runner:
            r1, w1 = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)
            first = next(iter(runner._clients)).sid
            r2, w2 = await asyncio.open_connection("127.0.0.1", port_of(runner))
            assert await until_closed(r1) == b""   # the first one is kicked (a reset on Windows)
            await until(lambda: runner.status.client_count == 1 and
                        next(iter(runner._clients)).sid != first)
            w2.close()
            await until(lambda: runner.status.client_count == 0)
        evs = hist.events()
        kick = line_events(evs, "kick")
        assert len(kick) == 1 and kick[0].sid == first, kick
        assert kick[0].attrs["why"].startswith("new client 127.0.0.1:"), kick
        closed = [e for e in of(evs, R.SESSION_CLOSE) if e.sid == first]
        assert closed and closed[0].attrs["reason"].startswith("kicked for new client"), closed
        print("a kick names the session kicked, whose close says why  OK")
    finally:
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- connect-out
async def t_connect_out() -> None:
    hist, device = Hist(), await FakeDevice().start()
    remote: dict = {}

    async def serve(reader, writer):
        remote["w"], remote["r"] = writer, reader

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    rport = server.sockets[0].getsockname()[1]
    try:
        m = mapping(0, mode="client", remote_host="127.0.0.1", remote_port=rport)
        async with running(m, device, hist) as runner:
            await until(lambda: "w" in remote and runner.status.client_count == 1)
            remote["w"].write(b"cmd")
            await remote["w"].drain()
            await until(lambda: bytes(device.heard) == b"cmd")
            device.say(b"resp")
            assert await read_exactly(remote["r"], 4) == b"resp"
        evs = hist.events()
        opened = of(evs, R.SESSION_OPEN, kind="connect-out")
        assert opened and opened[0].attrs["peer"] == f"127.0.0.1:{rport}", opened
        sid = opened[0].sid
        assert [(e.sid, e.data) for e in evs if e.type == R.TO_DEVICE] == [(sid, b"cmd")]
        closed = [e for e in of(evs, R.SESSION_CLOSE) if e.sid == sid]
        assert closed and closed[0].attrs["bytes_in"] == 3 and \
            closed[0].attrs["bytes_out"] == 4, closed
        print("connect-out: the link is a session with its target  OK")
    finally:
        server.close()
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- UDP
async def t_udp() -> None:
    hist, device = Hist(), await FakeDevice().start()
    port = free_udp_port()
    try:
        async with running(mapping(port, mode="udp"), device, hist):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            s.sendto(b"ping", ("127.0.0.1", port))
            await until(lambda: bytes(device.heard) == b"ping")
            label = f"127.0.0.1:{s.getsockname()[1]}"
            s.close()
        evs = hist.events()
        opened = of(evs, R.SESSION_OPEN, kind="udp")
        assert len(opened) == 1 and opened[0].attrs["peer"] == label, opened
        sid = opened[0].sid
        assert [(e.sid, e.data) for e in evs if e.type == R.TO_DEVICE] == [(sid, b"ping")]
        closed = of(evs, R.SESSION_CLOSE)
        assert closed and closed[0].sid == sid and \
            closed[0].attrs["reason"] == "mapping stopped" and \
            closed[0].attrs["bytes_in"] == 4, closed
        print("udp: a sender is a session, closed when the mapping stops  OK")
    finally:
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- serial pair
async def t_serial_pair() -> None:
    hist = Hist()
    a, b = await FakeDevice().start(), await FakeDevice().start()

    async def open_side(settings):
        return await (a if settings.port.endswith("A") else b).open(settings)

    m = MappingConfig.from_dict({"name": "pair", "kind": "serialbridge", "enabled": True,
                                 "serial": {"port": "/dev/s2n-pair-A"},
                                 "serial_b": {"port": "/dev/s2n-pair-B"}})
    runner = MappingRunner(m, logger=lambda _msg: None, history=hist.line)
    try:
        with mock.patch.object(serial_io, "open_serial", open_side), \
                mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
            await runner.start()
            await until(lambda: a.is_open and b.is_open and runner.status.state == "running")
            a.say(b"x1")
            await until(lambda: bytes(b.heard) == b"x1")
            b.say(b"y22")
            await until(lambda: bytes(a.heard) == b"y22")
            await runner.stop()
        evs = hist.events()
        pairs = [(e.direction, e.data) for e in evs if e.type == R.PAIR]
        assert pairs == [("A>B", b"x1"), ("B>A", b"y22")], pairs
        assert line_events(evs, "port-open")[0].attrs["device"] == \
            "/dev/s2n-pair-A <-> /dev/s2n-pair-B"
        assert line_events(evs, "port-close"), evs
        print("serial pair: PAIR A>B / B>A, the ports' open and close  OK")
    finally:
        await a.close()
        await b.close()
        hist.close()


# ---------------------------------------------------------------------------- port events
async def t_port_events() -> None:
    hist, device = Hist(), await FakeDevice().start()
    device.present = False
    try:
        async with running(mapping(free_port()), device, hist, wait_open=False) as runner:
            await until(lambda: runner.status.open_failures >= 4)
            device.present = True
            await until(lambda: runner._link.is_open)
            device.unplug()
            await until(lambda: runner.status.device_lost == 1)
        evs = hist.events()
        errors = line_events(evs, "port-error")
        first = [e for e in errors if not e.attrs["lost"]]
        texts = [e.attrs["error"] for e in first]
        assert len(texts) == len(set(texts)) >= 1, errors   # (not again while the same)
        lost = [e for e in errors if e.attrs["lost"]]
        assert len(lost) == 1, errors
        assert line_events(evs, "port-open") and line_events(evs, "port-close"), evs
        order = [e.attrs["what"] for e in evs if e.type == R.LINE_EVENT]
        assert order.index("port-open") > order.index("port-error"), order
        print("port errors: once per error, a loss with lost=true  OK")
    finally:
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- MQTT writes
class _Mqtt:
    def __init__(self) -> None:
        self.sent: list = []
        self.state: dict = {}

    def publish_raw(self, topic, payload, **_kw) -> None:
        self.sent.append((topic, payload))

    async def aclose(self) -> None:
        pass


async def t_mqtt_writes() -> None:
    for read_only in (False, True):
        hist, device = Hist(), await FakeDevice().start()
        try:
            m = mapping(free_port(), read_only=read_only)
            async with running(m, device, hist) as runner:
                stub = runner._mqtt = _Mqtt()
                runner._tx_topic = "plc/tx"
                task = asyncio.create_task(runner._mqtt_tx_loop())
                runner._on_mqtt_tx("plc/tx", b"AT\r")
                if read_only:
                    await until(lambda: stub.sent)
                else:
                    await until(lambda: bytes(device.heard) == b"AT\r")
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            evs = hist.events()
            opened = of(evs, R.SESSION_OPEN, kind="mqtt")
            assert len(opened) == 1 and opened[0].attrs["topic"] == "plc/tx", opened
            sid = opened[0].sid
            if read_only:
                refused = line_events(evs, "write-refused")
                assert refused and refused[0].sid == sid and \
                    refused[0].attrs["why"] == "mapping is read-only", refused
                assert not [e for e in evs if e.type == R.TO_DEVICE]
            else:
                assert [(e.sid, e.data) for e in evs if e.type == R.TO_DEVICE] == \
                    [(sid, b"AT\r")]
            closed = of(evs, R.SESSION_CLOSE)
            assert closed and closed[0].sid == sid and \
                closed[0].attrs["reason"] == "mapping stopped", closed
        finally:
            await device.close()
            hist.close()
    print("mqtt: writes in the name of an mqtt session, a refusal recorded  OK")


async def t_openstr() -> None:
    hist, device = Hist(), await FakeDevice().start()
    try:
        m = MappingConfig.from_dict({
            "name": "hist", "enabled": True, "serial": {"port": "/dev/s2n-hist-cap"},
            "network": {"bind_ip": "127.0.0.1", "port": free_port()},
            "options": {"openstr": "hi", "poll_string": "?", "poll_interval_s": 0.1}})
        async with running(m, device, hist):
            await until(lambda: bytes(device.heard).startswith(b"hi?"))
        to = [(e.sid, e.data) for e in hist.events() if e.type == R.TO_DEVICE]
        assert to[0] == (0, b"hi") and to[1] == (0, b"?"), to
        print("openstr and the poll string: ser2netweb's own (session 0)  OK")
    finally:
        await device.close()
        hist.close()


# ---------------------------------------------------------------------------- late stores
async def t_late_store() -> None:
    """A client that came while its line had no store (history turned on later, a slow
    start) gets a session of its own with its first bytes, never session 0; so does one
    whose line's store was replaced (history off and on)."""
    hist, other, device = Hist(), Hist(), await FakeDevice().start()
    store = hist.store
    hist.line.store = None
    try:
        async with running(mapping(free_port()), device, hist) as runner:
            r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)
            hist.line.store = store            # the history is turned on
            w.write(b"PASSWORD=secret\r\n")
            await w.drain()
            await until(lambda: bytes(device.heard).endswith(b"secret\r\n"))
            hist.line.store = other.store      # ... off and on again: another store
            w.write(b"again\r\n")
            await w.drain()
            await until(lambda: bytes(device.heard).endswith(b"again\r\n"))
            w.close()
            await until(lambda: runner.status.client_count == 0)
        for h, data in ((hist, b"PASSWORD=secret\r\n"), (other, b"again\r\n")):
            evs = h.events()
            opened = of(evs, R.SESSION_OPEN, kind="raw")
            assert len(opened) == 1 and opened[0].sid and \
                opened[0].attrs["resumed"] is True, evs
            to = [(e.sid, e.data) for e in evs if e.type == R.TO_DEVICE]
            assert to == [(opened[0].sid, data)], to
        closes = of(other.events(), R.SESSION_CLOSE)
        assert len(closes) == 1 and closes[0].attrs["reason"] == "closed by peer", closes
        print("a client that came before its line's store gets a session with its first "
              "bytes (also after a store change), never session 0  OK")
    finally:
        await device.close()
        hist.close()
        other.close()


def t_refusal_limit() -> None:
    """Refusals from many addresses can't fill a line's history: at most PER_MINUTE a
    minute in all; the next one after the minute says how many were held back."""
    gate = capture.RefusalLimiter(per_minute=20, every_s=0.3)
    let = [gate((f"10.0.{i // 250}.{i % 250}", "allow-list")) for i in range(30000)]
    through = [d for d in let if d is not None]
    assert len(through) == 20, len(through)
    time.sleep(0.35)
    after = gate(("10.9.9.9", "allow-list"))
    assert after == {"held": 29980, "addresses": 4096}, after   # (addresses counted to 4096)
    assert gate(("10.9.9.9", "allow-list")) is None              # (per address: once a minute)
    print("refusals: at most 20 a minute per line, then a count of those held back  OK")


# ---------------------------------------------------------------------------- Recorder
def _shape(events) -> list:
    return [(e.type, e.sid, e.payload if e.is_data else e.attrs, e.meta) for e in events]


def _script(line) -> None:
    sid = line.open_session("raw", "10.0.0.1:1")
    line.to_device(sid, b"one")
    line.to_device(sid, b"two", unit=5, tid=7)
    line.from_device(b"three")
    line.pair("B>A", b"four")
    line.event("break", "ali", sid, ms=250)
    line.from_device(b"five", sid)
    line.close_session(sid, "closed", bytes_in=6, bytes_out=5)


async def t_recorder() -> None:
    direct, batched = Hist(), Hist()
    try:
        rec = capture.Recorder(batched.line)
        _script(direct.line)
        t0 = time.time_ns()
        _script(rec)
        want, got = _shape(direct.events()), _shape(batched.events())
        assert got == want, (got, want)
        # the times are those of the calls, not of the hand-over
        assert all(e.ts >= t0 for e in batched.events())
        # traffic after the last control call: handed over by the tick
        rec.to_device(0, b"late")
        assert not [e for e in batched.events() if e.payload == b"late"]
        await asyncio.sleep(rec.TICK_S + 0.1)
        late = [e for e in batched.events() if e.payload == b"late"]
        assert len(late) == 1 and late[0].type == R.TO_DEVICE, late
        # BATCH_BYTES at once: no wait for the tick
        rec.from_device(b"x" * rec.BATCH_BYTES)
        assert rec._timer is None and not rec._buf
        # from another thread: to the line at once
        await asyncio.to_thread(rec.to_device, 9, b"thread")
        assert [e.sid for e in batched.events() if e.payload == b"thread"] == [9]
    finally:
        direct.close()
        batched.close()

    # a store with data_batch() gets the batch whole; without the engine's queue items the
    # records go one by one through the public API
    class BatchStore:
        def __init__(self):
            self.batches = []

        def data_batch(self, records):
            self.batches.append(list(records))

    class Bare:
        store = BatchStore()
    rec = capture.Recorder(Bare())
    rec.to_device(1, b"a")
    rec.from_device(b"b", 1, unit=1)
    rec.flush()
    assert [[(r[0], r[2], r[3], r[4]) for r in b] for b in Bare.store.batches] == \
        [[(R.TO_DEVICE, 1, b"a", None), (R.FROM_DEVICE, 1, b"b", {"unit": 1})]]
    hist = Hist()
    try:
        with mock.patch.object(capture, "_ITEMS", [None]):
            rec = capture.Recorder(hist.line)
            rec.to_device(3, b"pub")
            rec.pair("A>B", b"lic")
            rec.flush()
        assert [(e.type, e.sid, e.data) for e in hist.events() if e.is_data] == \
            [(R.TO_DEVICE, 3, b"pub"), (R.PAIR, 0, b"lic")]
    finally:
        hist.close()
    print("Recorder: the same records as direct calls, in order, times kept; tick, size, "
          "threads, data_batch  OK")


def main() -> int:
    for t in (t_raw, t_telnet_break, t_rfc2217_setting, t_refusals_kicks, t_connect_out,
              t_udp, t_serial_pair, t_port_events, t_mqtt_writes, t_openstr, t_recorder,
              t_late_store):
        asyncio.run(t())
    t_refusal_limit()
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
