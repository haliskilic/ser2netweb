"""The bridge's less travelled paths (ser2netweb/engine/bridge.py).

Each part is driven directly (a runner that is not started, its port and clients stand-ins)
or through a runner on tests/_device.py's stand-in device; nothing needs a real serial
port, so it runs on any OS. Checked:
  * what a client's disconnect is called: a reset (also Windows' wording), a peer that
    closed mid-read, an error with and without a message; nested exception groups;
  * traces: a trace file name that would leave the folder is refused at start; a rotation
    the file system refuses goes on in the same file (said once); a renewal whose new file
    can't be opened tells its waiter; nothing is queued while closing or paused; a second
    close is no error; deleting a folder as a file reports the error;
  * a client: a protocol that fails on the device's output is logged and the data skipped
    for it, a slow client whose queue is full is dropped (counted, aborted), a graceful
    close flushes what was queued after the closing mark and aborts a peer that takes
    nothing, the modem poll queues its notifications, a second graceful close is nothing
    and one with a full queue aborts; a pump that fails unexpectedly is logged, one that
    raises something that is no Exception goes up; a BREAK left on that can't be turned
    off is logged;
  * the runner's hold and deferred work: a release by a hold that is not the one in place
    does nothing, deferred work that fails is logged, work deferred again when another job
    took the port meanwhile, awaitable work done at once without a hold; who else writes
    (consoles, UDP, MQTT, the poll string; nobody on a read-only mapping) and why a write
    was refused;
  * MQTT writes: refused while a job holds the port, and when the port fails mid-write
    (answered on .../result); a message without a publisher is ignored;
  * the rest: settling and the open string without a port, a port setting that can't be
    put back, no keepalive is logged, UDP senders that only listen past the first 256 are
    rate-limited, a client accepted while the mapping stops is turned away, the writers
    remembered are bounded, a start that fails after its listener came up frees the port,
    the device's output goes to the MQTT publisher, a serial-to-serial bridge traces both
    directions and wakes its retry on a plugged-in port.

Run: python3 tests/serial/test_bridge_paths.py
"""
import asyncio
import contextlib
import os
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the checkout and ./lib on sys.path)
from tests._device import FakeDevice, FakeSerial, _fast_pause, running, until

from ser2netweb.config import MappingConfig
from ser2netweb.engine import bridge, serial_io, serial_link
from ser2netweb.engine.bridge import MappingRunner, Tracer, _ClientConn
from ser2netweb.engine.writerhold import WriterHold

if sys.version_info >= (3, 11):
    import builtins
    BaseGroup, Group = builtins.BaseExceptionGroup, builtins.ExceptionGroup
else:  # (the backport bridge.py uses on 3.10)
    from exceptiongroup import BaseExceptionGroup as BaseGroup
    from exceptiongroup import ExceptionGroup as Group


def net_mapping(**over):
    d = {"name": "paths", "serial": {"port": "/dev/ttyPATHS0", "baudrate": 9600},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": 0}}
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(d.get(key), dict):
            d[key] = {**d[key], **value}
        else:
            d[key] = value
    return MappingConfig.from_dict(d)


class Writer:
    """A client connection's writer: records what is written and how it ends."""

    def __init__(self, drain_hangs=False):
        self.transport = self
        self.data = bytearray()
        self.aborted = False
        self.closed = False
        self.drain_hangs = drain_hangs

    def write(self, data):
        self.data += data

    async def drain(self):
        if self.drain_hangs:
            await asyncio.Event().wait()

    def abort(self):
        self.aborted = True

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed or self.aborted

    async def wait_closed(self):
        pass

    def get_extra_info(self, name, default=None):
        return {"peername": ("10.9.8.7", 5555)}.get(name, default)


# --------------------------------------------------------------------------- functions
def test_describe_disconnect():
    with mock.patch.object(bridge, "sys", SimpleNamespace(platform="linux")):
        assert bridge.describe_disconnect(ConnectionResetError(104, "reset")) == \
            "connection reset by peer"
    with mock.patch.object(bridge, "sys", SimpleNamespace(platform="win32")):
        assert bridge.describe_disconnect(ConnectionResetError(10054, "reset")) == \
            "connection reset (by the peer, or TCP keepalive found it unreachable)"
    assert bridge.describe_disconnect(asyncio.IncompleteReadError(b"ab", 10)) == "closed by peer"
    assert bridge.describe_disconnect(ValueError("odd")) == "ValueError: odd"
    assert bridge.describe_disconnect(ValueError()) == "ValueError"
    nested = BaseGroup("outer", [Group("inner", [KeyError("k"), OSError(5)]), ValueError("v")])
    leaves = list(bridge._iter_leaf_exceptions(nested))
    assert [type(e) for e in leaves] == [KeyError, OSError, ValueError], leaves
    print("disconnect reasons: resets (Windows' wording too), a closed peer, errors with and "
          "without text; nested groups flattened  OK")


def test_trace_file_names_and_removal():
    folder = tempfile.mkdtemp(prefix="s2n_trace_")
    try:
        m = net_mapping(options={"trace_both": "t.log"})
        m.options.trace_both = "../escape.log"  # (a config the edits would never accept)
        logs = []
        assert bridge.open_tracer(m, folder, logs.append) is None
        assert len(logs) == 1 and logs[0].startswith("trace not written: "), logs
        sub = os.path.join(folder, "a-folder")
        os.makedirs(os.path.join(sub, "inside"))
        gone = os.path.join(folder, "never-there")
        out = bridge.remove_files([sub, gone])
        assert out[gone] is None, "a file that is gone already counts as removed"
        assert isinstance(out[sub], OSError) and os.path.isdir(sub), out
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("traces: a name that would leave the folder is refused at start; removing a "
          "folder reports why  OK")


def _options(**over):
    o = net_mapping(options={"trace_both": "t.log"}).options
    for k, v in over.items():
        setattr(o, k, v)
    return o


async def _renewal_fails(folder, logs):
    path2 = os.path.join(folder, "sub", "trace2.log")
    t2 = Tracer(path2, _options(trace_keep=0, trace_timestamp=False), log=logs.append)
    t2.write("net>ser", b"data")
    await until(lambda: os.path.exists(path2) and os.path.getsize(path2) > 0)
    await asyncio.sleep(0.05)
    shutil.rmtree(os.path.dirname(path2))
    with open(os.path.dirname(path2), "w", encoding="ascii") as fh:
        fh.write("a file where the folder was")
    future = t2.renew_if_older(time.time() + 60)
    try:
        await asyncio.wait_for(asyncio.wrap_future(future), 10)
    except OSError:
        pass
    else:
        raise AssertionError("a renewal that can't open its new file must say so")
    # paused (the folder is gone for good): notes are not queued
    t2.write("net>ser", b"more")
    await until(lambda: bool(t2.error))
    queued = t2._queued
    t2.annotate("clock stepped")
    assert t2._queued == queued, "a note while paused is not queued"
    await t2.aclose()


async def _tracer_edges():
    folder = tempfile.mkdtemp(prefix="s2n_tracer_")
    try:
        path = os.path.join(folder, "trace.log")
        os.makedirs(path + ".1" + os.sep + "busy")  # (a rotated name the system refuses)
        logs = []
        t = Tracer(path, _options(trace_max_mb=0.0001, trace_keep=1, trace_hexdump=False,
                                  trace_timestamp=False), log=logs.append)
        t.write("ser>net", b"")  # nothing to trace
        for _ in range(4):
            t.write("ser>net", b"x" * 80)
        await until(lambda: any("trace rotation failed" in line for line in logs))
        assert sum("trace rotation failed" in line for line in logs) == 1, \
            "said once (rate-limited), not at every rotation"
        await t.aclose()
        await t.aclose()  # a second close is no error
        with open(path, "rb") as fh:
            assert fh.read().count(b"ser>net ") >= 4, "the trace went on in the same file"
        t.write("ser>net", b"late")  # closed: ignored
        t.annotate("closed")

        # a renewal whose new file can't be opened: its waiter gets the error (POSIX: a
        # folder with a file open in it can't be removed on Windows)
        if os.name == "posix":
            await _renewal_fails(folder, logs)
        else:
            print("SKIP (part): a folder whose file is open can't be removed (Windows)")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_tracer_edges():
    asyncio.run(_tracer_edges())
    print("trace writer: a refused rotation goes on in the same file (said once), a renewal "
          "that can't open its file tells its waiter, nothing queued closed or paused  OK")


# --------------------------------------------------------------------------- one client
class Session:
    """A protocol session stand-in."""

    poll_interval = None

    def __init__(self, fail=False, empty=False, poll=b""):
        self.fail, self.empty, self._poll = fail, empty, poll

    def from_serial(self, data):
        if self.fail:
            raise UnicodeError("cannot encode")
        return b"" if self.empty else data

    def poll(self):
        return self._poll

    def take_net_out(self):
        return b""


def client(runner, writer=None, reader=None):
    c = _ClientConn(runner, reader or asyncio.StreamReader(), writer or Writer(), "10.9.8.7",
                    5555)
    return c


async def _client_output_paths():
    logs = []
    runner = MappingRunner(net_mapping(network={"client_queue_max": 16}), logger=logs.append)
    c = client(runner)
    c._session = Session(fail=True)
    c.feed_from_serial(b"abc")
    assert c._out.empty() and any("protocol error (from_serial) for 10.9.8.7:5555: "
                                  "UnicodeError: cannot encode" in line for line in logs), logs
    c._session = Session(empty=True)
    c.feed_from_serial(b"abc")
    assert c._out.empty() and c.bytes_out == 0, "nothing for the client: nothing queued"
    c._session = Session()
    for _ in range(16):
        c.feed_from_serial(b"chunk")
    assert c._out.qsize() == 16 and not c.closing
    c.feed_from_serial(b"one too many")
    assert c.closing and c.writer.aborted
    assert c.close_reason == "dropped: output queue full (slow client)"
    assert runner.status.queue_overflows == 1 and runner.status.dropped_clients == 1
    assert any("dropping slow client 10.9.8.7:5555: output queue full (16 chunks)" in line
               for line in logs), logs
    c.feed_from_serial(b"after")  # closing: nothing more
    assert c._out.qsize() == 16

    # graceful close: what was queued after the mark goes out, a peer that takes nothing
    # is cut off after TCP_CLOSE_TIMEOUT_S
    w = Writer(drain_hangs=True)
    c2 = client(runner, writer=w)
    c2._session = Session()
    with mock.patch.object(bridge, "TCP_CLOSE_TIMEOUT_S", 0.05):
        c2.request_graceful_close("closeon")
        c2.request_graceful_close("again")  # closing already: nothing
        c2._out.put_nowait(b"tail")
        pump = asyncio.ensure_future(c2._pump_serial_to_net())
        try:
            await asyncio.wait_for(c2._until_kicked(), 5)
        except bridge._Disconnect as e:
            assert str(e) == "closeon"
        else:
            raise AssertionError("asyncio.wait_for: not refused")
        pump.cancel()
    assert bytes(w.data) == b"tail" and w.aborted and c2.close_reason == "closeon"
    # a graceful close with a full queue: aborted at once
    c3 = client(runner)
    for _ in range(16):
        c3._out.put_nowait(b"x")
    c3.request_graceful_close()
    assert c3.closing and c3.writer.aborted

    # the modem-line poll: its notifications are queued for the client
    c4 = client(runner)
    c4._session = Session(poll=b"\xff\xfa\x2c\x6b\x30\xff\xf0")
    c4._session.poll_interval = 0.01
    poll = asyncio.ensure_future(c4._pump_poll())
    await until(lambda: not c4._out.empty())
    c4._closing = True
    await asyncio.wait_for(poll, 2)
    assert c4._out.get_nowait() == b"\xff\xfa\x2c\x6b\x30\xff\xf0"


def test_client_output_paths():
    asyncio.run(_client_output_paths())
    print("client output: a failing protocol logged, empty output skipped, a slow client "
          "dropped, graceful close flushes and cuts off, the modem poll queues  OK")


class Bail(BaseException):
    """Something that is no Exception (as a KeyboardInterrupt would be)."""


async def _client_pump_failures():
    logs = []
    runner = MappingRunner(net_mapping(), logger=logs.append)
    runner._link.writer = SimpleNamespace(is_closing=lambda: False)

    async def broken_write(data, source="", *, sid=0, hold=None):
        raise LookupError("a bug in a writer")

    for raised, expect in ((LookupError("a bug in a writer"), "logged"), (Bail(), "raised")):
        reader = asyncio.StreamReader()
        reader.feed_data(b"to the device")
        w = Writer()
        c = client(runner, writer=w, reader=reader)

        async def write(data, source="", *, sid=0, hold=None, _e=raised):
            raise _e

        runner.serial_write = write
        try:
            await asyncio.wait_for(c.run(), 5)
        except BaseGroup as eg:
            assert expect == "raised" and isinstance(eg.exceptions[0], Bail), eg
        else:
            assert expect == "logged", "a BaseException must go up"
            assert any("client 10.9.8.7:5555 pump error: LookupError: a bug in a writer" in line
                       for line in logs), logs
        assert w.closed, "the connection is closed either way"
    del runner.serial_write

    # a BREAK an RFC 2217 client left on that the port won't turn off: logged
    class Stuck(FakeSerial):
        @property
        def break_condition(self):
            return True

        @break_condition.setter
        def break_condition(self, value):
            if not value:
                raise OSError(5, "Input/output error")

    runner._link.serial = Stuck()
    c = client(runner)
    c._session = SimpleNamespace(break_left_on=lambda: True)
    c._release_break()
    assert any(line == "serial BREAK left on by 10.9.8.7:5555 not turned off: OSError: "
                       "[Errno 5] Input/output error" for line in logs), logs


def test_client_pump_failures():
    asyncio.run(_client_pump_failures())
    print("client pumps: an unexpected error is logged, a BaseException goes up, the "
          "connection closed; a BREAK that can't be turned off is logged  OK")


# --------------------------------------------------------------------------- runner parts
class Mqtt:
    def __init__(self):
        self.published = []
        self.fed = bytearray()

    def publish_raw(self, topic, payload):
        self.published.append((topic, bytes(payload)))

    def feed(self, data):
        self.fed += data

    async def aclose(self):
        pass


async def _hold_and_deferred():
    logs = []
    runner = MappingRunner(net_mapping(), logger=logs.append)
    job, other = WriterHold("sequence 'boot'"), WriterHold("transfer 'fw'")
    assert runner.hold_writers(job) is None
    assert runner.hold_writers(other) is job, "one hold at a time"
    assert runner._write_refusal() == "sequence 'boot' holds the serial port"
    done = []

    def fails():
        raise RuntimeError("port gone meanwhile")

    async def later():
        done.append("awaited")

    def again():
        done.append("again")

    runner.unless_held(fails, "the close string goes")
    runner.unless_held(again, "the settings are put back")
    runner.release_writers(other)  # not the hold in place: nothing happens
    assert runner.writer_hold is job and not done
    runner.release_writers(job)
    runner.hold_writers(other)  # another job takes the port before the deferred work runs
    await runner.deferred_done()
    assert done == [], "deferred again: another job holds the port"
    assert "after the hold: RuntimeError: port gone meanwhile" not in logs
    runner.release_writers(other)
    await runner.deferred_done()
    assert done == ["again"] and "after the hold: RuntimeError: port gone meanwhile" in logs, \
        (done, logs)
    runner.unless_held(later)  # no hold: done at once (an awaitable: in the background)
    await runner.deferred_done()
    assert done == ["again", "awaited"]
    assert runner._write_refusal() == "the serial port is not open"
    # the mapping stops before deferred work is done: it is dropped
    runner.hold_writers(job)
    runner.unless_held(again)
    runner._stop.set()
    runner.release_writers(job)
    await runner.deferred_done()
    assert done == ["again", "awaited"], "a stopping mapping does no deferred work"


def test_hold_and_deferred():
    asyncio.run(_hold_and_deferred())
    print("writer hold: a release by another hold does nothing, deferred work that fails is "
          "logged, deferred again under a new hold, awaitables at once  OK")


class Monitor:
    def __init__(self, label):
        self.writer_label = label


async def _other_writers():
    ro = MappingRunner(net_mapping(network={"read_only": True}))
    assert ro.other_writers() == [], "nobody writes to a read-only mapping"
    runner = MappingRunner(net_mapping(network={"mode": "udp"}))
    runner._monitors.add(Monitor("web console admin"))
    runner._monitors.add(Monitor(""))  # a read-only view: no label
    runner._tx_topic, runner._mqtt = "plant/tx", Mqtt()
    runner._poll_task = asyncio.ensure_future(asyncio.sleep(0))
    kinds = [(w["kind"], w["label"]) for w in runner.other_writers()]
    assert kinds == [("console", "web console admin"), ("udp", "UDP"),
                     ("mqtt", "MQTT plant/tx"), ("poll", "poll string")], kinds
    await runner._poll_task


def test_other_writers():
    asyncio.run(_other_writers())
    print("other writers: consoles, UDP, MQTT, the poll string; nobody on a read-only "
          "mapping  OK")


async def _mqtt_writes():
    logs = []
    runner = MappingRunner(net_mapping(), logger=logs.append)
    runner._on_mqtt_tx("plant/tx", b"ignored")  # no publisher (stopped): nothing
    mqtt = runner._mqtt = Mqtt()
    runner._tx_topic = "plant/tx"
    loop = asyncio.ensure_future(runner._mqtt_tx_loop())
    try:
        async def gone(data, source="", *, sid=0, hold=None):
            raise OSError(5, "Input/output error")

        runner.serial_write = gone
        runner._tx_queue.append(b"cmd1")
        runner._tx_queued = 4
        runner._tx_wake.set()
        await until(lambda: len(mqtt.published) == 1)
        assert mqtt.published[0] == ("plant/tx/result", b"error: [Errno 5] Input/output error")
        assert runner._tx_queued == 0

        async def refused(data, source="", *, sid=0, hold=None):
            return False

        runner.serial_write = refused
        hold = WriterHold("sequence 'boot'")
        runner._hold = hold  # queued before the hold came: refused, counted for the job
        runner._tx_queue.append(b"cmd2")
        runner._tx_queued = 4
        runner._tx_wake.set()
        await until(lambda: len(mqtt.published) == 2)
        assert mqtt.published[1] == ("plant/tx/result",
                                     b"error: sequence 'boot' holds the serial port")
        assert hold.counts == {"MQTT plant/tx": {"messages": 1}}, hold.counts
        assert any("MQTT write from plant/tx refused: sequence 'boot' holds the serial port"
                   in line for line in logs), logs
    finally:
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop


def test_mqtt_writes():
    asyncio.run(_mqtt_writes())
    print("MQTT writes: a port that fails mid-write and a hold answer error on .../result; "
          "no publisher: ignored  OK")


class RefusingPort(FakeSerial):
    def __setattr__(self, name, value):
        if name == "parity" and "parity" in self.__dict__:
            raise ValueError("parity E not supported by this adapter")
        super().__setattr__(name, value)


async def _runner_odds_and_ends():
    logs = []
    runner = MappingRunner(net_mapping(protocol="rfc2217"), logger=logs.append)
    await runner.serial_settled(100)  # no port: nothing to wait for
    await runner._send_open_string()   # no open string (and no port): nothing
    runner._drop(0, "nothing")
    assert runner.status.bytes_dropped == 0
    runner._enable_keepalive(SimpleNamespace(get_extra_info=lambda name: None), "10.0.0.1:1")
    assert "TCP keepalive not enabled for 10.0.0.1:1: no underlying socket" in logs, logs
    # an RFC 2217 client changed the parity and left: what can't be put back is logged
    rfc = MappingRunner(net_mapping(network={"protocol": "rfc2217"},
                                    serial={"parity": "E"},
                                    options={"rfc2217_restore_on_disconnect": True}),
                        logger=logs.append)
    port = RefusingPort()
    port.baudrate = 115200
    rfc._link.serial = port
    rfc._restore_port_settings()
    assert port.baudrate == 9600, "what can be put back is"
    assert any(line.startswith("serial setting not restored (parity 'E'): ValueError: parity E "
                               "not supported") for line in logs), logs
    # UDP senders that only listen: each named once, the 257th on a limited line
    udp = MappingRunner(net_mapping(network={"mode": "udp"}), logger=logs.append)
    before = len(logs)
    for i in range(258):
        udp.note_listener(f"10.1.{i // 256}.{i % 256}", 3)
    said = [line for line in logs[before:] if line.startswith("datagrams from")]
    assert len(said) == 257 and udp.status.bytes_dropped == 258 * 3, len(said)
    # a client accepted while the mapping stops is turned away
    runner._stop.set()
    w = Writer()
    assert await runner._admit(asyncio.StreamReader(), w) is None and w.closed
    handed = Writer()
    assert await runner._admit(asyncio.StreamReader(), handed, handed=True) is None
    assert not handed.closed, "a pool's client is left for the pool's next member"


def test_runner_odds_and_ends():
    asyncio.run(_runner_odds_and_ends())
    print("runner: no port to settle or greet, a setting that can't be put back, keepalive "
          "refused, listen-only UDP senders limited, clients during a stop turned away  OK")


async def _admit_while_port_opens():
    """A client of an RFC 2217 mapping waits for the port; the mapping stops meanwhile, or
    the port does not open in time for a pool's client."""
    runner = MappingRunner(net_mapping(network={"protocol": "rfc2217"},
                                       options={"rfc2217_net_timeout_s": 0.2}))
    handed = Writer()
    assert await runner._admit(asyncio.StreamReader(), handed, handed=True) is None
    assert not handed.closed, "not opened in time: handed back to the pool, not closed"
    waiting = asyncio.ensure_future(runner._admit(asyncio.StreamReader(), Writer()))
    await asyncio.sleep(0.05)
    runner._stop.set()
    runner._link.ready.set()  # the port opens just as the mapping stops
    w2 = Writer()
    late = asyncio.ensure_future(runner._admit(asyncio.StreamReader(), w2, handed=True))
    assert await asyncio.wait_for(waiting, 2) is None
    assert await asyncio.wait_for(late, 2) is None


async def _admission_refusals():
    rfc = MappingRunner(net_mapping(network={"protocol": "rfc2217"}))
    assert rfc.full, "an RFC 2217 mapping whose port is closed takes no client"
    runner = MappingRunner(net_mapping(network={"allowed_client_ips": ["192.0.2.0/24"]}))
    handed = Writer()  # from 10.9.8.7: not allowed
    assert await runner._admit(asyncio.StreamReader(), handed, handed=True) is None
    assert not handed.closed and not runner._clients, "a pool's client is left to the pool"
    own = Writer()
    assert await runner._admit(asyncio.StreamReader(), own) is None
    assert own.closed, "a client of the mapping's own port is closed"


def test_admission_refusals():
    asyncio.run(_admission_refusals())
    print("admission: a closed RFC 2217 port is full; a pool's client not allowed is left to "
          "the pool, the mapping's own is closed  OK")


def test_admit_while_port_opens():
    asyncio.run(_admit_while_port_opens())
    print("admission: a pool's client is handed back when the port does not open in time; "
          "one that waited is turned away when the mapping stops  OK")


# --------------------------------------------------------------------------- UDP senders
class Datagrams:
    """A UDP transport stand-in: records what is sent, or fails like the OS."""

    def __init__(self, fail=None):
        self.sent = []
        self.fail = fail

    def sendto(self, data, addr):
        if self.fail is not None:
            raise self.fail
        self.sent.append((bytes(data), addr))

    def get_extra_info(self, name, default=None):
        return default


async def _udp_senders():
    logs = []
    runner = MappingRunner(net_mapping(network={"mode": "udp"}), logger=logs.append)
    runner._link.writer = SimpleNamespace(is_closing=lambda: False)
    udp = bridge._UdpBridge(runner)
    udp.connection_made(Datagrams())
    with mock.patch.object(bridge, "UDP_SESSIONS_MAX", 2):
        udp.datagram_received(b"a", ("10.0.0.1", 1000))
        first = udp._senders[("10.0.0.1", 1000)]
        udp.datagram_received(b"b", ("10.0.0.2", 1000))
        first.queued = 0  # (written meanwhile)
        udp.datagram_received(b"c", ("10.0.0.3", 1000))
    assert list(udp._senders) == [("10.0.0.2", 1000), ("10.0.0.3", 1000)]
    assert first.reason == "too many senders" and first.session.closed, \
        "the sender heard from longest ago makes room"
    # past UDP_NEW_SESSIONS_PER_S new senders in a second: one shared session, which ends
    # once it is idle
    with mock.patch.object(bridge, "UDP_NEW_SESSIONS_PER_S", 0):
        udp.datagram_received(b"", ("10.0.0.4", 1000))
        udp.datagram_received(b"", ("10.0.0.5", 1000))
    many = udp._many
    assert many is not None and many.datagrams == 2 and ("10.0.0.4", 1000) not in udp._senders
    many.last -= udp._idle + 1
    udp._expire_sessions()
    assert udp._many is None and many.reason.startswith("no datagram for "), many.reason
    # the device's output to a target the OS refuses (a broadcast address): said with the
    # setting that allows it; any other failure is swallowed
    target = bridge._UdpTarget(udp, ("192.0.2.255", 9), "192.0.2.255:9")
    udp.transport = Datagrams(fail=PermissionError(13, "Permission denied"))
    udp.send_target(target, b"out")
    assert any("udp error: [Errno 13] Permission denied (to send to a broadcast address, "
               "allow broadcast: udp_broadcast)" in line for line in logs), logs
    udp.transport = Datagrams(fail=RuntimeError("closed transport"))
    udp.send_target(target, b"out")
    udp.transport = None
    udp.send_target(target, b"nothing")  # no socket (stopped): nothing to send
    # a sender let go while its datagrams were queued: its session ends once they are
    # written, also when the port fails that write
    udp.transport = Datagrams()

    async def fails(data, source="", *, sid=0, hold=None):
        raise OSError(5, "Input/output error")

    runner.serial_write = fails
    udp.datagram_received(b"queued", ("10.0.0.2", 1000))
    leaving = udp._senders[("10.0.0.2", 1000)]
    udp._end_sender(("10.0.0.2", 1000), "peer timeout")
    assert leaving.reason == "peer timeout" and not leaving.session.closed, "queued: open"
    task = asyncio.ensure_future(udp.run())
    try:
        await until(lambda: leaving.session.closed)
        assert leaving.queued == 0 and udp._queued == 0
    finally:
        runner._stop.set()
        udp._wake.set()
        await asyncio.wait_for(task, 5)


def test_udp_senders():
    asyncio.run(_udp_senders())
    print("UDP: the oldest sender makes room, a burst shares one session that ends when "
          "idle, a refused send to a target is said with its fix, a sender let go ends after "
          "its datagrams (also when the port fails)  OK")


# --------------------------------------------------------------------------- running ones
async def _running_paths():
    device = await FakeDevice().start()
    logs = []
    try:
        async with running(net_mapping(), device, logs) as runner:
            for i in range(bridge.INPUTS_KEPT + 3):
                assert await runner.serial_write(b"x", f"client 10.0.0.{i}:1")
            assert len(runner.inputs) == bridge.INPUTS_KEPT
            assert "client 10.0.0.0:1" not in runner.inputs
            assert list(runner.inputs)[-1] == f"client 10.0.0.{bridge.INPUTS_KEPT + 2}:1"
            mqtt = runner._mqtt = Mqtt()
            device.say(b"to the broker")
            await until(lambda: bytes(mqtt.fed) == b"to the broker")
            runner._mqtt = None
        # a start that fails once its listener is up: the port is free again
        m = net_mapping(options={"trace_both": "t.log"})
        broken = MappingRunner(m, logger=logs.append, trace_dir=tempfile.gettempdir())
        with mock.patch.object(bridge, "open_tracer", side_effect=RuntimeError("no traces")):
            try:
                await broken.start()
            except RuntimeError as e:
                assert str(e) == "no traces"
            else:
                raise AssertionError("the failure must be raised")
        assert broken._server is None and broken.status.state == "stopped"
    finally:
        await device.close()


def test_running_paths():
    asyncio.run(_running_paths())
    print("running: the writers remembered are bounded, the device's output reaches the MQTT "
          "publisher, a start failing after its listener frees it  OK")


async def _serial_bridge():
    a, b = await FakeDevice().start(), await FakeDevice().start()
    folder = tempfile.mkdtemp(prefix="s2n_pair_")
    logs = []

    async def open_serial(settings):
        dev = a if settings.port.endswith("A") else b
        return await dev.open(settings)

    m = MappingConfig.from_dict({
        "name": "pair", "kind": "serialbridge",
        "serial": {"port": "/dev/ttyPAIR_A"}, "serial_b": {"port": "/dev/ttyPAIR_B"},
        "options": {"trace_both": "pair.log", "trace_timestamp": False}})
    runner = MappingRunner(m, logger=logs.append, trace_dir=folder)
    try:
        with mock.patch.object(serial_io, "open_serial", open_serial), \
                mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
            b.present = False  # B is missing at first: the bridge retries
            await runner.start()
            await until(lambda: runner.status.open_failures >= 1)
            b.present = True
            runner.wake_serial()  # a port was plugged in: tried at once
            await until(lambda: a.is_open and b.is_open and runner.status.state == "running")
            a.say(b"from A")
            await until(lambda: bytes(b.heard) == b"from A")
            b.say(b"from B")
            await until(lambda: bytes(a.heard) == b"from B")
            await runner.stop()
        with open(os.path.join(folder, f"{m.id}-pair.log"), "rb") as fh:
            trace = fh.read()
        assert b"A>B from A" in trace and b"B>A from B" in trace, trace
    finally:
        await runner.stop()
        await a.close()
        await b.close()
        shutil.rmtree(folder, ignore_errors=True)


def test_serial_bridge():
    asyncio.run(_serial_bridge())
    print("serial-to-serial bridge: retried at once when a port is plugged in, both "
          "directions traced  OK")


def main():
    test_describe_disconnect()
    test_trace_file_names_and_removal()
    test_tracer_edges()
    test_client_output_paths()
    test_client_pump_failures()
    test_hold_and_deferred()
    test_other_writers()
    test_mqtt_writes()
    test_runner_odds_and_ends()
    test_admission_refusals()
    test_admit_while_port_opens()
    test_udp_senders()
    test_running_paths()
    test_serial_bridge()
    print("\nPASS: the bridge's less travelled paths")


if __name__ == "__main__":
    main()
