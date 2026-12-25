"""The engine's supervision and protocol helpers at their edges
(ser2netweb/engine/supervisor.py, serial_link.py, portlist.py, pool.py, writerhold.py,
protocols/, serial_io.py, tls.py).

Checked:
  * supervisor: a mapping whose runner can't be built from its settings stays listed with
    why (starting it fails with that, viewers attached to it are closed when it goes, a
    write to it is refused); a bind retry logs a changed error with its hint, ends at an
    error that is no bind error, and when cancelled waits for an attempt under way; a
    mapping deleted before its turn in start_all is skipped; a failing before_stop hook is
    logged and the runner stopped all the same; a mapping whose stop outlived stop_all can
    be removed (also from the order); restart_mapping replaces the runner;
  * serial link: a session that ends without saying why counts as the device going away;
    what follows the port failing is logged, not raised; no hint for a port that is
    another USB device now;
  * port list: a ttyS port whose sysfs entry can't be read is "can't tell"; a serial
    driver's node that can't be stat'ed is skipped; port names that are blank are no
    port; the signature of a sysfs tree with an entry that is no link; the watcher
    survives a failing on_change and a failing scan;
  * a port pool: a client a member hands back and that left meanwhile is closed, not
    refused; no sockets while it does not listen;
  * a writer hold counts at most SOURCES_MAX sources apart (the rest under "others") and
    ignores empty discards;
  * protocols: an unknown protocol is refused; the representations of BREAK and a
    PortCommand; the base session's defaults; RFC 2217 through PortManager's own
    interfaces (feed / filter), a setting change whose recorder fails, a request the
    port fails in an unexpected way answered with the current setting, a modem-line poll
    that fails;
  * TLS: a listener without a certificate, a certificate the system fails to read, a pin
    that is no fingerprint;
  * a USB identity with another location does not match.

Run: python3 tests/serial/test_engine_edges.py
"""
import asyncio
import contextlib
import errno
import os
import shutil
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the checkout and ./lib on sys.path)

from serial import rfc2217 as pyserial_rfc2217

from ser2netweb.config import AppConfig, MappingConfig, NetworkSettings, PortPool, SerialSettings
from ser2netweb.engine import (bindhint, pool, portlist, protocols, serial_io, serial_link,
                               supervisor, tls, writerhold)
from ser2netweb.engine.bridge import MappingRunner, RunnerStatus
from ser2netweb.engine.netguard import BindError
from ser2netweb.engine.protocols.base import BREAK, PortCommand, ProtocolSession
from ser2netweb.engine.protocols.rfc2217 import Rfc2217Session, _ModemSafeSerial
from ser2netweb.engine.supervisor import Supervisor

IAC, SB, SE = 255, 250, 240
COM_PORT = 44


async def until(check, timeout=10.0):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.01)


# fixed port: a value in the configuration only; the runners are stand-ins that bind nothing
def mapping(mid, port=4001, enabled=True, name=None):
    return MappingConfig.from_dict({
        "id": mid, "name": name or mid, "enabled": enabled,
        "serial": {"port": f"/dev/s2n-edges-{mid}"},
        "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": port}})


class Scripted:
    """A runner whose start() does what the test's script says, attempt by attempt."""

    script: list = []
    instances: list = []

    def __init__(self, m, log=None, trace_dir=None, state_dir=None):
        self.mapping = m
        self.status = RunnerStatus(state="stopped")
        self.stops = 0
        self.stop_gate = None  # an asyncio.Event stop() waits for
        Scripted.instances.append(self)

    async def start(self):
        step = Scripted.script.pop(0) if Scripted.script else None
        if isinstance(step, asyncio.Event):
            await step.wait()
            step = Scripted.script.pop(0) if Scripted.script else None
        if isinstance(step, BaseException):
            raise step
        self.status.state = "running"

    async def stop(self):
        self.stops += 1
        if self.stop_gate is not None:
            await self.stop_gate.wait()
        self.status.state = "stopped"

    def add_monitor(self, mon): pass
    def discard_monitor(self, mon): pass
    def add_traffic_monitor(self, mon): pass
    def discard_traffic_monitor(self, mon): pass


@contextlib.contextmanager
def scripted_runners(*steps):
    Scripted.script = list(steps)
    Scripted.instances = []
    with mock.patch.object(supervisor, "make_runner", Scripted), \
            mock.patch.object(serial_link.Backoff, "pause", lambda self: 0.02), \
            mock.patch.object(bindhint, "unprivileged_port_start", lambda: 1024):
        yield


# --------------------------------------------------------------------------- supervisor
class Viewer:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


async def _unbuildable():
    logs = []
    sup = Supervisor(logger=logs.append)

    def broken(m, *a, **k):
        raise TypeError("'<' not supported between instances of 'str' and 'int'")

    with mock.patch.object(supervisor, "make_runner", broken):
        ok, why = await sup.apply_mapping(mapping("u1"))
    assert not ok and why.startswith("its settings can't be used: '<' not supported"), why
    runner = sup.get_runner("u1")
    assert runner.status.state == "error" and runner.status.last_error == why
    assert await runner.serial_write(b"data") is False, "nothing to write to"
    console, hexview, gone = Viewer(), Viewer(), Viewer()
    runner.add_monitor(console)
    runner.add_traffic_monitor(hexview)
    runner.add_monitor(gone)
    runner.discard_monitor(gone)
    with mock.patch.object(supervisor, "make_runner", Scripted):
        Scripted.script, Scripted.instances = [], []
        ok, _ = await sup.apply_mapping(mapping("u1"))  # fixed: the stand-in is replaced
    assert ok and console.closed and hexview.closed and not gone.closed, \
        "the viewers of the replaced stand-in are closed (one taken off before is not)"
    assert any("start failed: its settings can't be used" in line for line in logs), logs
    await sup.stop_all()


def test_unbuildable_mapping():
    asyncio.run(_unbuildable())
    print("a runner that can't be built: listed with why, start fails, writes refused, its "
          "viewers closed when it is replaced  OK")


async def _retry_paths():
    logs = []
    sup = Supervisor(logger=logs.append)
    m = mapping("r1", port=80)  # a privileged port: the hint applies to EACCES
    denied = BindError(f"[Errno {errno.EACCES}] error while attempting to bind on address "
                       "('127.0.0.1', 80): permission denied")
    denied.errno = errno.EACCES
    with scripted_runners(BindError("[Errno 98] address already in use"), denied,
                          RuntimeError("the serial port's driver crashed")):
        ok, _ = await sup.apply_mapping(m)
        assert not ok and "r1" in sup._retries
        await until(lambda: "r1" not in sup._retries)
        runner = sup.get_runner("r1")
        assert runner.status.state == "error"
        assert runner.status.last_error == "the serial port's driver crashed"
    text = "\n".join(logs)
    assert "[r1] start failed again: [Errno 13]" in text, text
    hint = bindhint.explain(bindhint.hint(denied, 80))
    assert hint and f"[r1] {hint}" in text, "a changed error says its hint"
    assert "[r1] start failed: the serial port's driver crashed" in text, \
        "an error that is no bind error ends the retries"
    await sup.stop_all()

    # a retry cancelled while an attempt is under way waits for the attempt to end
    gate = asyncio.Event()
    sup = Supervisor(logger=logs.append)
    with scripted_runners(BindError("address already in use"), gate, None):
        await sup.apply_mapping(mapping("r2"))
        task = sup._retries["r2"]
        await until(lambda: len(Scripted.script) == 1)  # the attempt waits on the gate
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "a cancelled retry waits for the attempt under way"
        gate.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert task.cancelled()
    await sup.stop_all()


def test_retry_paths():
    asyncio.run(_retry_paths())
    print("bind retry: a changed error with its hint, another error ends it, a cancel waits "
          "for the attempt under way  OK")


async def _start_all_and_stops():
    logs = []
    # fixed port: configuration values only (scripted runners bind nothing)
    config = AppConfig.from_dict({"mappings": [mapping("a", 4101).to_dict(),
                                               mapping("gone", 4102).to_dict(),
                                               mapping("off", 4103, enabled=False).to_dict()]})
    lookup = {m.id: m for m in config.mappings if m.id != "gone"}
    sup = Supervisor(logger=logs.append, lookup=lookup.get)

    async def fussy(mid):
        raise RuntimeError(f"no hook for {mid}")

    sup.before_stop = fussy
    with scripted_runners():
        await sup.start_all(config)
        assert sup.get_runner("gone") is None, "deleted before its turn: not started"
        assert sup.get_runner("a").status.state == "running"
        assert sup.get_runner("off").status.state == "stopped"
        first = sup.get_runner("a")
        ok, msg = await sup.restart_mapping(config.mappings[0])
        assert ok and msg == "started" and sup.get_runner("a") is not first and first.stops == 1
        assert "before stopping a: RuntimeError('no hook for a')" in logs, logs
        second = sup.get_runner("a")
        ok, msg = await sup.start_mapping(config.mappings[0])
        assert ok and msg == "started" and second.stops == 1, "a start applies it again"
        built = []
        assert await sup.renew_tls("a", lambda: built.append(1)) is None, \
            "no TLS listener: nothing to renew"
        assert built == [], "nothing is built for a mapping without a TLS listener"
        # a placeholder of a mapping the order doesn't have yet is added to it
        # fixed port: a stopped placeholder, nothing listens
        late = mapping("late", 4104, enabled=False)
        sup._ensure_stopped_placeholder(late)
        assert "late" in sup._order and sup.get_runner("late").status.state == "stopped"
        # a stop that outlives stop_all: the mapping can still be removed
        sup.before_stop = None
        sup.get_runner("a").stop_gate = gate = asyncio.Event()
        with mock.patch.object(supervisor, "STOP_ALL_TIMEOUT_S", 0.1):
            await sup.stop_all()
        assert "a" in sup._late and sup.get_runner("a") is None and "a" in sup._order
        await sup.remove_mapping("a")
        assert "a" not in sup._order, "removed from the order at once"
        gate.set()
        await until(lambda: "a" not in sup._late)


def test_start_all_and_stops():
    asyncio.run(_start_all_and_stops())
    print("start_all skips a deleted mapping; a failing before_stop is logged; restart; a "
          "late stop's mapping can be removed  OK")


# --------------------------------------------------------------------------- serial link
async def _link_paths():
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    opens = 0

    async def open_serial(settings):
        nonlocal opens
        opens += 1
        r, w = await asyncio.open_connection("127.0.0.1", port)
        return r, w, SimpleNamespace(), settings.port

    logs = []
    status = RunnerStatus()
    stop = asyncio.Event()
    changes = []

    def on_change(ser):
        changes.append(ser)
        raise RuntimeError("the session could not follow")

    link = serial_link.SerialLink(SerialSettings(port="/dev/ttyEDGE0"), status, stop,
                                  logs.append, on_change=on_change, owner="m")

    async def session(reader, writer):
        return  # ends without saying why

    with mock.patch.object(serial_io, "open_serial", open_serial), \
            mock.patch.object(serial_link.Backoff, "pause", lambda self: 0.02):
        task = asyncio.ensure_future(link.run(session))
        await until(lambda: status.device_lost >= 1)
        stop.set()
        await asyncio.wait_for(task, 5)
    server.close()
    assert status.last_error == "serial EOF / device removed", status.last_error
    assert status.state == "reconnecting" or status.reconnects >= 1
    assert any(line.startswith("serial port change not taken up: RuntimeError: the session "
                               "could not follow") for line in logs), logs
    assert changes and changes[-1] is None, "the close is passed on too"
    with mock.patch.object(serial_io, "resolve_device",
                           side_effect=serial_io.ForeignDevice(errno.ENODEV, "another device")):
        assert serial_link.explain(OSError(errno.EBUSY, "busy"),
                                   SerialSettings(port="/dev/ttyEDGE0")) is None


def test_link_paths():
    asyncio.run(_link_paths())
    print("serial link: a session that just ends is a lost device; a failing follower is "
          "logged; no hint for another USB device  OK")


# --------------------------------------------------------------------------- port list
def test_portlist_edges():
    folder = tempfile.mkdtemp(prefix="s2n_portlist_")
    try:
        if sys.platform.startswith("linux"):
            assert portlist.has_hardware("/dev/ttyS7", sys_class=folder) is None, \
                "no sysfs entry: can't tell"
            # a serial driver whose nodes can't all be stat'ed
            nodes = os.path.join(folder, "dev")
            os.makedirs(nodes)
            for n in ("ttyEDGE0", "ttyEDGE1"):
                open(os.path.join(nodes, n), "w").close()
            drivers = os.path.join(folder, "drivers")
            with open(drivers, "w", encoding="ascii") as fh:
                fh.write(f"edge {nodes}/ttyEDGE 240 0-3 serial\n")

            def stat_device(node):
                if node.endswith("0"):
                    raise PermissionError(errno.EACCES, "denied")
                return SimpleNamespace(st_mode=0o20660, st_rdev=os.makedev(240, 1))
            assert portlist.serial_devices(drivers, stat_device) == [f"{nodes}/ttyEDGE1"]
            # a sysfs tree with an entry that is no link
            tree = os.path.join(folder, "class")
            os.makedirs(os.path.join(tree, "ttyEDGE9"))
            os.symlink("../../devices/x/ttyEDGE8", os.path.join(tree, "ttyEDGE8"))
            sig = portlist.port_signature(tree, link_dirs=(os.path.join(folder, "none"),))
            assert sig == ((("ttyEDGE8", "../../devices/x/ttyEDGE8"), ("ttyEDGE9", "")), ((),)), \
                sig
        else:
            print("SKIP (part): sysfs and /proc/tty are Linux's")
        assert portlist.same_port("", "/dev/ttyS0") is False and not portlist.same_port("COM1", "")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("port list: unreadable sysfs entries, nodes that can't be stat'ed, blank names, a "
          "tree entry that is no link  OK")


async def _watcher_survives():
    calls = {"sig": 0}

    def signature():
        calls["sig"] += 1
        if calls["sig"] > 1:
            raise OSError(errno.EIO, "sysfs went away")
        return ("one",)

    scans = {"n": 0}
    changes = []

    def on_change(ports):
        changes.append(ports)
        raise RuntimeError("a listener failed")

    def snapshot():  # the first list, then a failing enumeration, then a changed list
        scans["n"] += 1
        if scans["n"] == 2:
            raise RuntimeError("enumeration failed")
        return [{"device": "/dev/ttyEDGE0" if scans["n"] == 1 else "/dev/ttyEDGE1"}]

    with mock.patch.object(portlist, "snapshot", snapshot):
        w = portlist.PortWatcher(interval=0.02, on_change=on_change, signature=signature)
        await w.start()
        try:
            await until(lambda: len(changes) >= 2)  # the first list, then the changed one
            await asyncio.sleep(0.1)  # failing scans and signatures: the watcher goes on
            assert w._task is not None and not w._task.done(), "the watcher must keep going"
            assert [p["device"] for p in w.get()] == ["/dev/ttyEDGE1"]
        finally:
            await w.stop()
    assert await asyncio.wait_for(portlist.async_snapshot(), 30) is not None


def test_watcher_survives():
    asyncio.run(_watcher_survives())
    print("port watcher: a failing on_change, signature or scan does not stop it  OK")


# --------------------------------------------------------------------------- pool, hold
class HandsBack:
    """A pool member that takes the client's connection for a while and hands it back
    (its port did not open in time), after the client has left."""

    def __init__(self):
        self.mapping = SimpleNamespace(id="m1", name="m1")
        self.asked = 0
        self.writer = None

    def free_for(self, ip):
        return True

    def lets_in(self, ip):
        return True

    async def take_client(self, reader, writer):
        self.asked += 1
        self.writer = writer
        await reader.read()  # until the client is gone
        return None


async def _pool_hand_back():
    member = HandsBack()
    logs = []
    p = pool.PoolListener(PortPool(name="p", bind_ip="127.0.0.1", port=0), lambda: [member],
                          logs.append)
    assert p.sockets == [], "not listening: no sockets"
    await p.start()
    try:
        port = p.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        await until(lambda: member.asked == 1)
        w.close()
        await until(lambda: member.writer.transport.is_closing())
        await asyncio.sleep(0.05)
        assert p.refused == 0 and p.handed == 0, "a client that left is no refusal"
        assert not any("rejected" in line for line in logs), logs
    finally:
        await p.stop()
    assert p.sockets == []


def test_pool_hand_back():
    asyncio.run(_pool_hand_back())
    print("port pool: a handed-back client that left is closed, not refused  OK")


async def _pool_without_a_running_member():
    """Every member stopped (its runner stays, as the supervisor's list has it): the log
    says so, not that the client is missing from an allow-list."""
    logs = []
    member = MappingRunner(MappingConfig.from_dict({
        "name": "lab-1", "serial": {"port": "/dev/ttyFAKE"},
        "network": {"bind_ip": "127.0.0.1", "port": 4001, "pool": "lab"}}))
    p = pool.PoolListener(PortPool(name="lab", bind_ip="127.0.0.1", port=0), lambda: [member],
                          logs.append)
    await p.start()
    try:
        r, w = await asyncio.open_connection("127.0.0.1", p.sockets[0].getsockname()[1])
        assert await asyncio.wait_for(r.read(), 5) == b""
        w.close()
        said = [line for line in logs if "rejected" in line]
        assert len(said) == 1 and said[0].endswith("the pool has no running mapping"), said
    finally:
        await p.stop()


def test_pool_without_a_running_member():
    asyncio.run(_pool_without_a_running_member())
    print("port pool: only stopped members: the log says that none runs  OK")


def test_writer_hold_sources():
    hold = writerhold.WriterHold("sequence 'boot'")
    hold.discard("10.0.0.1:5000", 0)
    hold.discard("10.0.0.1:5000", -3)
    assert hold.total == 0 and hold.discarded == {}, "empty discards count nothing"
    for i in range(writerhold.SOURCES_MAX):
        hold.discard(f"client {i}", 1)
    hold.discard("one too many", 5)
    hold.refuse("another one", "breaks")
    hold.discard("client 0", 2)
    assert len(hold.discarded) == writerhold.SOURCES_MAX + 1
    assert hold.discarded["others"] == 5 and hold.discarded["client 0"] == 3
    report = hold.report()
    assert report["bytes"] == writerhold.SOURCES_MAX + 7
    assert report["sources"][0]["source"] == "others" and report["sources"][0]["bytes"] == 5
    assert hold.counts == {"another one": {"breaks": 1}}, "counts have their own table"
    print("writer hold: sources past SOURCES_MAX count as 'others'; empty discards nothing  OK")


# --------------------------------------------------------------------------- protocols
class Port:
    def __init__(self):
        self.baudrate, self.bytesize, self.parity, self.stopbits = 9600, 8, "N", 1
        self.xonxoff = self.rtscts = self.dsrdtr = False
        self.rts = self.dtr = True
        self.break_condition = False
        self.cts = self.dsr = self.ri = self.cd = False

    def reset_input_buffer(self):
        pass

    def reset_output_buffer(self):
        pass


class FlakyBaud(Port):
    """A port whose baud rate read fails once (a driver hiccup), then works."""

    fail_next = False

    def __getattribute__(self, name):
        if name == "baudrate" and object.__getattribute__(self, "fail_next"):
            object.__setattr__(self, "fail_next", False)
            raise RuntimeError("driver hiccup")
        return object.__getattribute__(self, name)


def sub(command, value=b""):
    return bytes([IAC, SB, COM_PORT, command]) + value + bytes([IAC, SE])


def test_protocol_helpers():
    try:
        protocols.make_session("ssh", None)
    except ValueError as e:
        assert str(e) == "Unknown protocol: 'ssh'"
    else:
        raise AssertionError("an unknown protocol must be refused")
    assert repr(BREAK) == "BREAK"
    assert repr(PortCommand(lambda: None, settle=True)) == "PortCommand(settle=True)"
    base = ProtocolSession()
    assert base.initial_net_bytes() == b"" and base.take_net_out() == b"" and base.poll() == b""
    assert base.from_network(b"") == b"" and base.from_serial(b"x") == b"x"
    print("protocols: unknown names refused, BREAK / PortCommand representations, the base "
          "session's defaults  OK")


def test_rfc2217_port_manager_interfaces():
    port = Port()
    session = Rfc2217Session(port, poll_interval=0)
    session.take_net_out()
    pm = session._pm
    # PortManager's own interfaces: filter() (a generator) and feed()
    assert list(pm.filter(b"ab\xff\xffcd")) == [b"ab\xffcd"]
    assert list(pm.filter(b"")) == []
    out = pm.feed(b"x" + sub(1, struct.pack("!I", 19200)) + b"y")
    assert out == b"xy" and port.baudrate == 19200, (out, port.baudrate)
    answer = session.take_net_out()
    assert sub(101, struct.pack("!I", 19200)) in answer, answer
    # a recorder that fails does not break the session
    logs = []

    def broken(*a):
        raise RuntimeError("history unavailable")

    proxy = _ModemSafeSerial(Port(), log=logs.append, on_setting=broken)
    proxy.baudrate = 38400
    assert proxy.baudrate == 38400
    assert logs == ["RFC 2217: setting change not recorded: RuntimeError: history unavailable"], \
        logs
    proxy.timeout = 0  # (no RFC 2217 setting: passed on as it is)
    assert proxy._ser.timeout == 0
    # a request the port fails in an unexpected way: answered with the current setting
    flaky = FlakyBaud()
    notes = []
    s2 = Rfc2217Session(flaky, poll_interval=0, log=notes.append)
    s2.take_net_out()
    flaky.fail_next = True
    s2.from_network(sub(1, struct.pack("!I", 57600)))
    answer = s2.take_net_out()
    assert sub(101, struct.pack("!I", 9600)) in answer, answer
    assert flaky.baudrate == 9600
    assert any("failed (RuntimeError: driver hiccup); answered with the current setting" in n
               for n in notes), notes
    # a modem-line check that fails: the poll answers what is pending, nothing more
    s3 = Rfc2217Session(Port(), poll_interval=1.0)
    s3._pm.check_modem_lines = mock.Mock(side_effect=OSError(errno.EIO, "gone"))
    s3.take_net_out()
    assert s3.poll() == b""
    assert pyserial_rfc2217.SET_BAUDRATE == b"\x01"
    print("RFC 2217: PortManager's feed / filter, a failing recorder logged, an unexpected "
          "failure answered with the current setting, a failing modem-line poll  OK")


# --------------------------------------------------------------------------- tls, usb
def test_tls_edges():
    try:
        tls.tls_context(server_side=True)
    except tls.TlsFileError as e:
        assert e.kind == "no_cert" and "needs a certificate and a key" in str(e), e
    else:
        raise AssertionError("a listener without a certificate must be refused")
    folder = tempfile.mkdtemp(prefix="s2n_tls_")
    try:
        cert = os.path.join(folder, "cert.pem")
        with open(cert, "w", encoding="ascii") as fh:
            fh.write("-----BEGIN CERTIFICATE-----\n")

        class FailingContext:
            def load_cert_chain(self, *a, **k):
                raise OSError(errno.EIO, "Input/output error")

        try:
            tls.load_cert_chain(FailingContext(), cert)
        except tls.TlsFileError as e:
            assert e.kind == "unreadable" and e.detail == "Input/output error", (e.kind, e.detail)
            assert str(e) == ("the TLS certificate or key can't be read: Input/output error")
        else:
            raise AssertionError("an I/O error while loading must be a TlsFileError")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    net = NetworkSettings(mode="client", tls=True, tls_fingerprint="not-a-fingerprint")
    writer = SimpleNamespace(get_extra_info=lambda name: None)
    try:
        tls.check_server(net, writer)
    except ConnectionError as e:
        assert str(e) == ("tls_fingerprint 'not-a-fingerprint' is not a SHA-256 fingerprint "
                          "(64 hex digits)"), e
    else:
        raise AssertionError("a pin that is no fingerprint must end the link")
    print("TLS: no certificate for a listener, an I/O error loading one, a pin that is no "
          "fingerprint  OK")


def test_usb_location_mismatch():
    port = {"vid": "0403", "pid": "6001", "serial_number": "A1", "location": "1-1.2"}
    assert serial_io._match_listed(port, {"vid": "0403", "location": "1-1.2"})
    assert not serial_io._match_listed(port, {"vid": "0403", "location": "1-1.3"}), \
        "the same adapter type in another socket is another port"
    print("USB identity: another location does not match  OK")


def main():
    test_unbuildable_mapping()
    test_retry_paths()
    test_start_all_and_stops()
    test_link_paths()
    test_portlist_edges()
    test_watcher_survives()
    test_pool_hand_back()
    test_pool_without_a_running_member()
    test_writer_hold_sources()
    test_protocol_helpers()
    test_rfc2217_port_manager_interfaces()
    test_tls_edges()
    test_usb_location_mismatch()
    print("\nPASS: engine supervision and protocol helpers at their edges")


if __name__ == "__main__":
    main()
