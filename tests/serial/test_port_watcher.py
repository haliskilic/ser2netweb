"""The serial port list is enumerated when it may have changed, not at every poll.

Checks (stand-in snapshot and signature; nothing is enumerated for real):
  * port_signature reads what changes when a port comes or goes: on Linux the sysfs tty
    entries (and where they point) and the /dev/serial link directories (a stand-in tree);
    on Windows the registry's SERIALCOMM values (a stand-in winreg, so it runs anywhere);
  * PortWatcher polls the signature and takes the list again only when it changed, when it
    can't be read, and at least every full_interval; an unchanged poll keeps the list fresh
    for the engine (portlist.recent);
  * current(max_age) takes the list when it is older than that, once for any number of
    callers at once, and not when it is fresh; on_change is called when the set of ports
    changes (what wakes the mappings waiting for a port);
  * a list still being taken WAIT_S after it was begun is not waited for by current() (the
    last one is answered, as a fleet view's 3 s read needs; a caller that comes later does
    not wait again), and is kept when it comes; one that fails gives the last one too, and
    does not stop the start-up.

Run: python3 tests/serial/test_port_watcher.py
"""
import asyncio
import logging
import os
import shutil
import sys
import tempfile
import threading
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT  # noqa: F401  (sys.path setup)

from ser2netweb.engine import portlist


def test_signature_linux_tree():
    if not sys.platform.startswith("linux"):
        print("SKIP port_signature (sysfs): Linux only")
        return
    d = tempfile.mkdtemp(prefix="s2n_sig_")
    try:
        sys_tty, by_id, by_path = (os.path.join(d, n) for n in ("tty", "by-id", "by-path"))
        os.makedirs(sys_tty)
        os.symlink("../../devices/platform/serial8250/tty/ttyS0", os.path.join(sys_tty, "ttyS0"))

        def sig():
            return portlist.port_signature(sys_tty, (by_id, by_path))

        first = sig()
        assert first == ((("ttyS0", "../../devices/platform/serial8250/tty/ttyS0"),), ((), ())), first
        assert sig() == first, "nothing changed"
        os.symlink("../../devices/pci0000:00/usb1/1-1/1-1:1.0/ttyUSB0/tty/ttyUSB0",
                   os.path.join(sys_tty, "ttyUSB0"))
        plugged = sig()
        assert plugged != first
        os.makedirs(by_id)
        os.symlink("/dev/ttyUSB0", os.path.join(by_id, "usb-1a86_USB_Serial-if00-port0"))
        linked = sig()
        assert linked != plugged, "udev's link, made a moment after the tty, counts"
        os.remove(os.path.join(sys_tty, "ttyUSB0"))  # the same name in another USB socket
        os.symlink("../../devices/pci0000:00/usb1/1-2/1-2:1.0/ttyUSB0/tty/ttyUSB0",
                   os.path.join(sys_tty, "ttyUSB0"))
        assert sig() != linked, "a tty that sits elsewhere now counts"
        assert portlist.port_signature(os.path.join(d, "missing")) is None
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("port_signature: sysfs ttys (and where they sit) and the /dev/serial links  OK")


def test_signature_windows_registry():
    class Key:
        def __init__(self, values):
            self.values = values

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    values = [("\\Device\\VCP0", "COM5"), ("\\Device\\Serial0", "COM1")]
    fake = types.SimpleNamespace(HKEY_LOCAL_MACHINE=object())
    fake.OpenKey = lambda root, path: Key(list(values))

    def enum(key, i):
        if i >= len(key.values):
            raise OSError(259, "No more data is available")
        return key.values[i][0], key.values[i][1], 1

    fake.EnumValue = enum
    with mock.patch.dict(sys.modules, {"winreg": fake}):
        assert portlist._serialcomm() == (("\\Device\\Serial0", "COM1"), ("\\Device\\VCP0", "COM5"))

        def missing(root, path):
            raise FileNotFoundError(2, "The system cannot find the file specified")

        fake.OpenKey = missing
        assert portlist._serialcomm() == (), "no key: no ports yet"
    print("port_signature (Windows): the registry's COM ports, () without the key  OK")


async def _watcher():
    lists = {"ports": [{"device": "/dev/ttyS0"}]}
    sig = {"value": ("a",)}
    scans = []
    changes = []

    def snapshot():
        scans.append(1)
        return [dict(p) for p in lists["ports"]]

    def signature():
        if isinstance(sig["value"], Exception):
            raise sig["value"]
        return sig["value"]

    async def polls(n, w):
        for _ in range(n):
            await asyncio.sleep(w.interval * 1.5)

    async def until(cond, timeout=10.0):  # (a busy machine may run the polls late)
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not cond() and loop.time() < end:
            await asyncio.sleep(0.01)
        return cond()

    with mock.patch.object(portlist, "snapshot", snapshot):
        w = portlist.PortWatcher(interval=0.02, on_change=changes.append, full_interval=3600,
                                 signature=signature)
        await w.start()
        try:
            assert len(scans) == 1 and w.get() == [{"device": "/dev/ttyS0"}] and w.version == 1
            await polls(5, w)
            assert len(scans) == 1, f"nothing changed, yet {len(scans)} scans"
            assert portlist.recent(max_age=0.5) == [{"device": "/dev/ttyS0"}], \
                "an unchanged poll keeps the list fresh for the engine"
            # a port comes: one scan, on_change with the new list
            lists["ports"] = [{"device": "/dev/ttyS0"}, {"device": "/dev/ttyUSB0"}]
            sig["value"] = ("a", "b")
            assert await until(lambda: w.version == 2), (len(scans), w.version)
            await polls(3, w)
            assert len(scans) == 2, len(scans)
            assert changes and [p["device"] for p in changes[-1]] == ["/dev/ttyS0", "/dev/ttyUSB0"]
            # the UI asks: a fresh list is served as it is, an old one is taken again, once
            # for all who ask at the same time
            await w.current()
            assert len(scans) == 2
            got = await asyncio.gather(*(w.current(max_age=0.0) for _ in range(5)))
            assert len(scans) == 3 and all(len(g) == 2 for g in got), len(scans)
            # a signature that can't be read: the list is taken at every poll
            sig["value"] = None
            before = len(scans)
            assert await until(lambda: len(scans) >= before + 3), (before, len(scans))
            sig["value"] = OSError("sysfs gone")
            before = len(scans)
            assert await until(lambda: len(scans) >= before + 3), (before, len(scans))
        finally:
            await w.stop()
        # at least every full_interval, even when nothing seems to change
        scans.clear()
        sig["value"] = ("same",)
        w = portlist.PortWatcher(interval=0.02, full_interval=0.05, signature=signature)
        await w.start()
        try:
            assert await until(lambda: len(scans) >= 3), len(scans)
        finally:
            await w.stop()
        assert portlist.recent() is None, "a stopped watcher's list is not used"


def test_watcher_scans_on_change_and_demand():
    asyncio.run(_watcher())
    print("PortWatcher: enumerates when the signature changes, can't be read, at the full "
          "interval and on demand (once for concurrent callers); unchanged polls keep "
          "portlist.recent fresh  OK")


async def _stopped_mid_scan(ends: str):
    """A list being taken when the watcher stops (its scan runs on, shielded for whoever
    waits on it) ends ``while stopping`` (its thread is done, the loop not back to it yet:
    what a slow runner does) or ``after`` the stop."""
    slow, entered, release = {"on": False}, threading.Event(), threading.Event()
    sig = {"value": ("a",)}

    def snapshot():
        if slow["on"]:
            entered.set()
            release.wait(10)
        return [{"device": "/dev/ttyS0"}]

    async def until(cond, timeout=10.0):
        end = asyncio.get_running_loop().time() + timeout
        while not cond() and asyncio.get_running_loop().time() < end:
            await asyncio.sleep(0.01)
        return cond()

    loop = asyncio.get_running_loop()
    handed = threading.Event()
    real = loop.call_soon_threadsafe

    def call_soon_threadsafe(*args, **kwargs):  # (a thread hands its result to the loop)
        handle = real(*args, **kwargs)
        handed.set()
        return handle

    with mock.patch.object(portlist, "snapshot", snapshot):
        w = portlist.PortWatcher(interval=0.02, full_interval=3600,
                                 signature=lambda: sig["value"])
        await w.start()
        try:
            slow["on"], sig["value"] = True, ("a", "b")  # the next poll takes the list: slowly
            assert await until(entered.is_set), "the scan started"
            scan = w._scanning
            assert scan is not None and not scan.done()
            if ends == "while stopping":
                with mock.patch.object(loop, "call_soon_threadsafe", call_soon_threadsafe):
                    release.set()
                    assert handed.wait(10), "the scan's thread handed its list to the loop"
        finally:
            await w.stop()
        assert portlist.recent() is None, "a stopped watcher's list is not used"
        release.set()
        await asyncio.wait_for(asyncio.shield(scan), 10)
        assert portlist.recent() is None, "nor once the scan it was taking ends"


def test_watcher_stopped_mid_scan():
    for ends in ("while stopping", "after"):
        asyncio.run(_stopped_mid_scan(ends))
    print("PortWatcher: a list being taken when it stops is not used (portlist.recent) when "
          "the scan ends while it stops or after  OK")


async def _slow_scan():
    slow, release = {"on": False}, threading.Event()
    calls = []

    def snapshot():
        calls.append(1)
        if slow["on"] == "fail":
            raise OSError("sysfs read failed")
        if slow["on"]:
            release.wait(10)
            return [{"device": "/dev/ttyS0"}, {"device": "/dev/ttyUSB0"}]
        return [{"device": "/dev/ttyS0"}]

    loop = asyncio.get_running_loop()
    with mock.patch.object(portlist, "snapshot", snapshot):
        w = portlist.PortWatcher(interval=3600, full_interval=3600, signature=lambda: ("a",))
        w.WAIT_S = 0.3
        await w.start()
        try:
            slow["on"] = True   # (the kernel prints its log in the reader's time)
            # (a list taken within the clock's tick is fresh even for max_age=0: Windows'
            # monotonic clock moves in steps of about 16 ms)
            await asyncio.sleep(0.05)
            t0 = loop.time()
            got = await asyncio.gather(*(w.current(max_age=0.0) for _ in range(3)))
            took = loop.time() - t0
            assert all(g == [{"device": "/dev/ttyS0"}] for g in got), got
            assert 0.25 <= took < 2.0, took
            assert len(calls) == 2, f"one scan for the callers, {len(calls)} in all"
            scan = w._scanning
            assert scan is not None and not scan.done(), "the scan goes on"
            t0 = loop.time()
            again = await w.current(max_age=0.0)   # (the scan under way is WAIT_S old)
            assert again == [{"device": "/dev/ttyS0"}] and len(calls) == 2, (again, calls)
            assert loop.time() - t0 < 0.25, "not waited for again"
            release.set()
            await asyncio.wait_for(asyncio.shield(scan), 10)
            assert [p["device"] for p in w.get()] == ["/dev/ttyS0", "/dev/ttyUSB0"]
            assert w.version == 2, "the list that came late is kept (a port came)"
            slow["on"] = "fail"
            await asyncio.sleep(0.05)
            got = await w.current(max_age=0.0)
            assert [p["device"] for p in got] == ["/dev/ttyS0", "/dev/ttyUSB0"], \
                ("a scan that fails: the last list", got)
        finally:
            release.set()
            await w.stop()


def test_current_does_not_wait_long():
    asyncio.run(_slow_scan())
    print("PortWatcher.current: a list that takes longer than WAIT_S is not waited for (the "
          "last one is answered, one scan for all callers) and is kept when it comes; one "
          "that fails: the last one too  OK")


async def _failing_start():
    broken = {"on": True}

    def snapshot():
        if broken["on"]:
            raise OSError("no SetupAPI")
        return [{"device": "COM3"}]
    lines = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    logger = logging.getLogger("ser2net")
    logger.addHandler(handler)
    changes = []
    try:
        with mock.patch.object(portlist, "snapshot", snapshot):
            w = portlist.PortWatcher(interval=0.02, signature=lambda: ("a",),
                                     on_change=changes.append)
            await w.start()
            try:
                assert w.get() == [] and await w.current() == []
                await asyncio.sleep(0.1)
                assert len(lines) == 1 and "no SetupAPI" in lines[0], lines
                broken["on"] = False
                end = asyncio.get_running_loop().time() + 10
                while not w.get() and asyncio.get_running_loop().time() < end:
                    await asyncio.sleep(0.01)
                assert w.get() == [{"device": "COM3"}] == changes[-1], (w.get(), changes)
            finally:
                await w.stop()
    finally:
        logger.removeHandler(handler)


def test_failing_start():
    asyncio.run(_failing_start())
    print("PortWatcher: a list that can't be taken does not stop the start-up; it is logged "
          "once and tried again at the polls  OK")


def main():
    test_signature_linux_tree()
    test_signature_windows_registry()
    test_watcher_scans_on_change_and_demand()
    test_watcher_stopped_mid_scan()
    test_current_does_not_wait_long()
    test_failing_start()
    print("\nPASS: the port list is enumerated when it may have changed")


if __name__ == "__main__":
    main()
