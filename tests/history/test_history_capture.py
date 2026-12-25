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

Through the production wiring (the web app's AppState: MappingLines, the Recorder in front
of each mapping's line, HistoryManager): traffic collected before a new size, history off
and a clear is written before them (a clear removes a password typed just before it);
what is sent while the history is off is not recorded; after it is on again a client's
bytes are in a resumed session of their own, never session 0. A UDP mapping gives at most
UDP_NEW_SESSIONS_PER_S new senders a second a session of their own (the others share one);
refusals held back past the line's cap are said when the minute is over.

Run: python3 tests/history/test_history_capture.py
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._device import FakeDevice, _fast_pause, until
from tests._server import free_port, free_udp_port

from ser2netweb.config import MappingConfig
from ser2netweb.engine import bridge, serial_io, serial_link
from ser2netweb.engine.bridge import MappingRunner
from ser2netweb.history import capture
from ser2netweb.history import records as R
from ser2netweb.history.manager import Line, mapping_key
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
        self.store.flush().result(60)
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
async def running(m: MappingConfig, device, hist: Hist, wait_open: bool = True,
                  line=None):
    """A started runner recording into `hist`'s line (or `line`: a Recorder in front of
    it, as MappingLines gives runners)."""
    runner = MappingRunner(m, logger=lambda _msg: None,
                           history=line if line is not None else hist.line)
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
        shown = [(e.no, e.attrs.get("what"), e.attrs.get("error"), e.attrs.get("lost"))
                 for e in evs if e.type == R.LINE_EVENT]
        # (not again while the same: a failed open is recorded when its text differs from
        # the last one recorded since the port was last open; on Windows a missing
        # device's error may alternate, A B A, and after an open the same one comes again)
        said, fails = None, 0
        for e in evs:
            if e.type != R.LINE_EVENT:
                continue
            if e.attrs.get("what") == "port-open":
                said = None
            elif e.attrs.get("what") == "port-error" and not e.attrs.get("lost"):
                assert e.attrs["error"] != said, shown
                said, fails = e.attrs["error"], fails + 1
        assert fails, shown
        lost = [e for e in errors if e.attrs["lost"]]
        assert len(lost) == 1, shown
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
    whose line's store was replaced (history off and on). Through a Recorder, as runners
    record: what it collected goes to the store it was collected for, within its tick
    too; nothing is collected while the line has no store."""
    hist, other, device = Hist(), Hist(), await FakeDevice().start()
    store = hist.store
    hist.line.store = None
    rec = capture.Recorder(hist.line)
    try:
        async with running(mapping(free_port()), device, hist, line=rec) as runner:
            r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
            await until(lambda: runner.status.client_count == 1)

            async def send(data: bytes) -> None:
                w.write(data)
                await w.drain()
                await until(lambda: bytes(device.heard).endswith(data))
            await send(b"BEFORE-ON\r\n")         # (no store: not recorded)
            hist.line.store = store                # the history is turned on
            await send(b"PASSWORD=secret\r\n")
            hist.line.store = other.store          # ... off and on again, within the tick
            await send(b"again\r\n")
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
              "bytes (also after a store change, within the Recorder's tick), never "
              "session 0  OK")
    finally:
        await device.close()
        hist.close()
        other.close()


W = "f00000000001"


def _wired_events(a: App, key: str) -> list:
    capture.line_of(a.state, key).flush()
    store = a.state.history.store(key)
    if store is not None:
        store.flush().result(60)
    with HistoryReader(os.path.join(a.state.history.folder, key)) as r:
        return [e for e in r.iter_events() if e.type != R.SNAPSHOT]


async def _wired(a: App, port: int) -> None:
    device = await FakeDevice().start()
    key, hist = mapping_key(W), a.state.history
    with mock.patch.object(serial_io, "open_serial", device.open), \
            mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
        await a.state.supervisor.apply_mapping(a.state.config.get_mapping(W))
        runner = a.state.supervisor.get_runner(W)
        # (the runner records through the mapping's Recorder, as in production)
        assert isinstance(runner.history, capture.Recorder), runner.history
        await until(lambda: runner._link.is_open and device.is_open)
        r, w = await asyncio.open_connection("127.0.0.1", port)
        await until(lambda: runner.status.client_count == 1)

        async def send(data: bytes) -> None:
            w.write(data)
            await w.drain()
            await until(lambda: bytes(device.heard).endswith(data))
        try:
            # each step right after the traffic (well within the Recorder's tick)
            await send(b"T1\r\n")
            await hist.set_line(key, {"mb": 50}, user="admin")
            await send(b"T2\r\n")
            await send(b"BEFORE-OFF\r\n")
            await hist.set_line(key, {"off": True}, user="admin")
            await send(b"WHILE-OFF\r\n")
            await hist.set_line(key, {}, user="admin")
            await send(b"AFTER-ON\r\n")
            evs = _wired_events(a, key)
            rows = [e.data if e.type == R.TO_DEVICE else
                    ("open", e.sid, e.attrs.get("resumed")) if e.type == R.SESSION_OPEN else
                    e.attrs.get("what") for e in evs
                    if e.type in (R.TO_DEVICE, R.SESSION_OPEN, R.LINE_EVENT)]
            at = {v: i for i, v in enumerate(rows) if not isinstance(v, tuple)}
            assert at[b"T1\r\n"] < at["history-limit"] < at[b"T2\r\n"] < \
                at[b"BEFORE-OFF\r\n"] < at["history-off"] < at["history-on"] < \
                at[b"AFTER-ON\r\n"], rows
            assert b"WHILE-OFF\r\n" not in at, rows        # (no history then)
            to = [(e.sid, e.data) for e in evs if e.type == R.TO_DEVICE]
            assert all(sid for sid, _d in to), to         # never session 0
            first = next(sid for sid, d in to if d == b"T1\r\n")
            after = next(sid for sid, d in to if d == b"AFTER-ON\r\n")
            assert [sid for sid, d in to if d != b"AFTER-ON\r\n"] == [first] * 3, to
            resumed = [v for v in rows if isinstance(v, tuple) and v[1] == after]
            assert after != first and resumed == [("open", after, True)], rows
            assert rows.index(resumed[0]) < at[b"AFTER-ON\r\n"], rows
            # a clear right after a password: nothing of it is left
            await send(b"PASSWORD=secret\r\n")
            assert await hist.delete(key, user="admin") == "cleared"
            await send(b"LATER\r\n")
            evs = _wired_events(a, key)
            assert not [e for e in evs if e.is_data and b"secret" in e.payload], evs
            later = [e for e in evs if e.type == R.TO_DEVICE]
            assert [e.data for e in later] == [b"LATER\r\n"] and later[0].sid == after, later
            # what the Recorder holds goes first before a chain head is taken (the files
            # have it at once, the Recorder not flushed by the test)
            await send(b"X-HEAD\r\n")
            await hist.chain_head(key)
            with HistoryReader(os.path.join(hist.folder, key)) as reader:
                assert [e for e in reader.iter_events() if e.type == R.TO_DEVICE
                        and e.data == b"X-HEAD\r\n"], "the chain head missed what was sent"
            # a backup restore that turns the history off right after traffic, and on: the
            # traffic first; history-on the new store's first record; a watcher's session
            # (the console that only shows what comes) resumed there too, its close says
            # since when
            await send(b"BEFORE-RESTORE\r\n")
            async with hist.changing(user="admin", why="backup x"):
                async with a.state.edit_config():
                    a.state.config.history.lines[key] = {"off": True}
            watcher = capture.Session(capture.line_of(a.state, key), "console",
                                      "10.0.0.5:1", "op", "operator")
            assert watcher.sid == 0
            async with hist.changing(user="admin", why="backup y"):
                async with a.state.edit_config():
                    a.state.config.history.lines.pop(key, None)
            watcher.received(5)
            await send(b"AFTER-RESTORE\r\n")
            watcher.close("closed")
            evs = _wired_events(a, key)
            rows = [e.data if e.type == R.TO_DEVICE else
                    ("open", e.attrs.get("kind")) if e.type == R.SESSION_OPEN else
                    ("close", e.attrs.get("kind"), "resumed_at" in e.attrs)
                    if e.type == R.SESSION_CLOSE else e.attrs.get("what") for e in evs
                    if e.type in (R.TO_DEVICE, R.SESSION_OPEN, R.SESSION_CLOSE,
                                  R.LINE_EVENT)]
            on = len(rows) - 1 - rows[::-1].index("history-on")
            assert rows.index(b"BEFORE-RESTORE\r\n") < rows.index("history-off") < on, rows
            assert [r for r in rows[on + 1:] if isinstance(r, tuple)][:2] == \
                [("open", "console"), ("open", "raw")] or \
                [r for r in rows[on + 1:] if isinstance(r, tuple)][:2] == \
                [("open", "raw"), ("open", "console")], rows[on:]
            assert all(not isinstance(r, tuple) or r[0] != "open" for r in rows[on - 1:on]), \
                rows                                       # (nothing of it before)
            assert ("close", None, True) in rows[on:], rows[on:]   # (resumed_at)
        finally:
            w.close()
            await a.state.supervisor.stop_all()
            await device.close()


def test_wired() -> None:
    port = free_port()
    with App({"mappings": [{"id": W, "name": "wired", "enabled": True,
                            "serial": {"port": "/dev/s2n-hist-wired"},
                            "network": {"bind_ip": "127.0.0.1", "port": port}}]}) as a:
        a.loop.run_until_complete(a.state.write_config())
        a.loop.run_until_complete(a.state.history.start())
        try:
            a.loop.run_until_complete(_wired(a, port))
        finally:
            a.loop.run_until_complete(a.state.history.close())
    print("production wiring: traffic before a new size, history off and a clear is "
          "written before them; nothing while off; a resumed session after, never "
          "session 0  OK")


async def t_refusal_summary() -> None:
    """The refusals held back past the line's cap are recorded when the minute is over,
    also when no refusal comes after them (a scan that stopped)."""
    hist, device = Hist(), await FakeDevice().start()
    try:
        with mock.patch.object(capture.RefusalLimiter, "PER_MINUTE", 1), \
                mock.patch.object(capture.RefusalLimiter, "EVERY_S", 0.3):
            m = mapping(free_port(), allowed_client_ips=["10.9.9.9"])
            async with running(m, device, hist) as runner:
                for _ in range(6):
                    r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
                    await until_closed(r)
                    w.close()
                await asyncio.sleep(0.5)
                evs = hist.events()
        refused = line_events(evs, "refused")
        assert len(refused) == 2 and refused[0].attrs["why"] == "allow-list", refused
        assert refused[1].attrs["held"] == 5 and refused[1].attrs["addresses"] == 1 and \
            refused[1].attrs["why"] == "held back", refused[1].attrs
        # one address that retries, under the line's cap: its repeats are said on time too
        hist2 = Hist()
        try:
            with mock.patch.object(capture.RefusalLimiter, "PER_MINUTE", 100), \
                    mock.patch.object(capture.RefusalLimiter, "EVERY_S", 0.3), \
                    mock.patch.object(capture.RepeatGate, "__init__",
                                      _gate_every(0.3)):
                m = mapping(free_port(), allowed_client_ips=["10.9.9.9"])
                async with running(m, device, hist2) as runner:
                    for _ in range(6):
                        r, w = await asyncio.open_connection("127.0.0.1", port_of(runner))
                        await until_closed(r)
                        w.close()
                    await asyncio.sleep(0.5)
                    evs = hist2.events()
            refused = line_events(evs, "refused")
            assert len(refused) == 2 and refused[1].attrs.get("repeated") == 5 and \
                refused[1].attrs.get("repeats") == {"127.0.0.1 allow-list": 5}, \
                [e.attrs for e in refused]
        finally:
            hist2.close()
        print("refusals: those held back, by the line's cap and per address, are said when "
              "the minute is over  OK")
    finally:
        await device.close()
        hist.close()


async def t_udp_many() -> None:
    """A host that rotates its source port: at most UDP_NEW_SESSIONS_PER_S new senders a
    second get a session of their own, the others' datagrams share one (counted); every
    datagram reaches the device."""
    hist, device = Hist(), await FakeDevice().start()
    port = free_udp_port()
    n = 100
    try:
        async with running(mapping(port, mode="udp"), device, hist, line=capture.Recorder(
                hist.line)) as runner:
            socks = []
            for i in range(n):
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.bind(("127.0.0.1", 0))
                s.sendto(b"d%03d;" % i, ("127.0.0.1", port))
                socks.append(s)
            await until(lambda: len(device.heard) == 5 * n)
            udp = runner._udp
            assert len(udp._senders) <= bridge.UDP_NEW_SESSIONS_PER_S * 2, len(udp._senders)
            # a known sender's datagrams make no label (an address parse) each
            labels = []
            real_label = bridge._udp_label

            def counted(addr):
                labels.append(addr)
                return real_label(addr)
            with mock.patch.object(bridge, "_udp_label", counted):
                for _ in range(50):
                    socks[0].sendto(b"k", ("127.0.0.1", port))
                await until(lambda: len(device.heard) == 5 * n + 50)
            assert len(labels) <= 1, len(labels)   # (the peer changing to it: once)
            for s in socks:
                s.close()
        evs = hist.events()
        opened = of(evs, R.SESSION_OPEN, kind="udp")
        many = [e for e in opened if e.attrs.get("many")]
        own = [e for e in opened if not e.attrs.get("many")]
        assert len(many) == 1 and many[0].attrs["peer"] == "many senders", opened
        assert len(own) < n and len(own) <= bridge.UDP_NEW_SESSIONS_PER_S * 2, len(own)
        closed = {e.sid: e.attrs for e in of(evs, R.SESSION_CLOSE)}
        assert closed[many[0].sid]["datagrams"] == n - len(own), closed[many[0].sid]
        got = b"".join(e.data for e in evs if e.type == R.TO_DEVICE)
        assert sorted(got.replace(b"k", b"").split(b";")[:-1]) == \
            [b"d%03d" % i for i in range(n)], got
        print("udp: new senders past the rate share one session (counted), all recorded  OK")
    finally:
        await device.close()
        hist.close()


def _gate_every(every_s: float):
    """RepeatGate.__init__ with its interval set (the runners make theirs with the
    limiter's)."""
    real = capture.RepeatGate.__init__

    def init(self, *_a, **kw):
        kw.pop("every_s", None)
        real(self, every_s, **kw)
    return init


def t_refusal_limit() -> None:
    """Refusals from many addresses can't fill a line's history: at most PER_MINUTE a
    minute in all; the next one after the minute says how many were held back (no
    summary without a loop to time it: a later refusal says it)."""
    now = [1000.0]   # (a clock of its own: 30000 calls take a while on a busy machine)
    with mock.patch.object(capture, "time", mock.Mock(wraps=time, monotonic=lambda: now[0])):
        _refusal_limit(now)


def _refusal_limit(now) -> None:
    gate = capture.RefusalLimiter(per_minute=20, every_s=0.3)
    let = [gate((f"10.0.{i // 250}.{i % 250}", "allow-list")) for i in range(30000)]
    through = [d for d in let if d is not None]
    assert len(through) == 20, len(through)
    now[0] += 0.35
    after = gate(("10.9.9.9", "allow-list"))
    assert after == {"held": 29980, "addresses": 4096}, after   # (addresses counted to 4096)
    assert gate(("10.9.9.9", "allow-list")) is None              # (per address: once a minute)
    print("refusals: at most 20 a minute per line, then a count of those held back  OK")


# ---------------------------------------------------------------------------- Recorder
def _shape(events) -> list:
    """The records as written, without the steady time of the hand-over (mono_ns)."""
    return [(e.type, e.sid, e.payload if e.is_data else
             {k: v for k, v in e.attrs.items() if k != "mono_ns"}, e.meta) for e in events]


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
        sid = rec.open_session("raw", "10.0.0.2:1")   # (a sid the store handed out)
        await asyncio.to_thread(rec.to_device, sid, b"thread")
        assert [e.sid for e in batched.events() if e.payload == b"thread"] == [sid]
    finally:
        direct.close()
        batched.close()

    # a store with data_batch() gets the batch whole; a stand-in without it gets the
    # records one by one through the public API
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
    class Single:
        def __init__(self):
            self.calls = []

        def to_device(self, sid, data, **meta):
            self.calls.append(("to", sid, data, meta))

        def from_device(self, data, sid=0, **meta):
            self.calls.append(("from", sid, data, meta))

        def pair(self, tag, data):
            self.calls.append(("pair", tag, data))

    class Plain:
        store = Single()
    rec = capture.Recorder(Plain())
    rec.to_device(3, b"pub")
    rec.from_device(b"x", 3, unit=2)
    rec.pair("B>A", b"lic")
    rec.flush()
    assert Plain.store.calls == [("to", 3, b"pub", {}), ("from", 3, b"x", {"unit": 2}),
                                 ("pair", "B>A", b"lic")], Plain.store.calls
    print("Recorder: the same records as direct calls, in order, times kept; tick, size, "
          "threads, data_batch  OK")


def main() -> int:
    for t in (t_raw, t_telnet_break, t_rfc2217_setting, t_refusals_kicks, t_connect_out,
              t_udp, t_serial_pair, t_port_events, t_mqtt_writes, t_openstr, t_recorder,
              t_late_store, t_refusal_summary, t_udp_many):
        asyncio.run(t())
    t_refusal_limit()
    test_wired()
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
