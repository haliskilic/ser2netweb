"""Files and names the engine reads: serial ports without /proc/tty/drivers, TLS files.

  * where /proc/tty/drivers is hidden (the systemd units' ProcSubset=pid) the serial ports
    come from /sys/class/tty: those with a device behind them, by their number;
  * a by-id link that appears after its port counts as a change of the list;
  * a CA, certificate or key path that names a device, a pipe or a huge file is refused at
    once, and a context remembers which certificate it was made from;
  * one port pool that fails in an unexpected way doesn't end the others' start;
  * utc_text() writes a date after the year 3000.

Run: python3 tests/serial/test_port_files.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests import _server  # noqa: F401  (puts lib/ on sys.path)

from ser2netweb import clock
from ser2netweb.config import PortPool
from ser2netweb.engine import netguard, pool, portlist, tls


def test_ports_from_sysfs():
    if sys.platform == "win32":
        assert portlist._sysfs_devices("x", os.stat) == []
        return
    tmp = tempfile.mkdtemp(prefix="s2n-tty-")
    try:
        for name, number, hw in (("ttymxc1", "207:17", True), ("tty0", "4:0", False),
                                 ("ttyCH343USB0", "170:0", True), ("ttyOLD", "5:9", True)):
            os.makedirs(os.path.join(tmp, name, *(["device"] if hw else [])))
            with open(os.path.join(tmp, name, "dev"), "w", encoding="ascii") as fh:
                fh.write(number + "\n")
        nodes = {"/dev/ttymxc1": (207, 17), "/dev/ttyCH343USB0": (170, 0), "/dev/tty0": (4, 0),
                 "/dev/ttyOLD": (5, 8)}

        def stat_device(path):
            return types.SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(*nodes[path]))
        got = portlist.serial_devices(os.path.join(tmp, "none"), stat_device, tmp)
        assert got == ["/dev/ttyCH343USB0", "/dev/ttymxc1"], got
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("serial ports from sysfs where /proc/tty/drivers is hidden  OK")


def test_late_link():
    changes: list = []
    w = portlist.PortWatcher(on_change=changes.append)
    port = {"device": "/dev/ttyUSB0", "by_id": None, "by_path": None}
    w._apply([port])
    w._apply([dict(port)])
    assert len(changes) == 1, changes
    w._apply([{**port, "by_id": "/dev/serial/by-id/usb-x"}])
    assert len(changes) == 2 and w.get()[0]["by_id"], changes
    print("a by-id link that comes later is a change  OK")


def test_tls_files():
    tmp = tempfile.mkdtemp(prefix="s2n-tlsf-")
    try:
        paths = [("ca_unreadable", tmp)]
        big = os.path.join(tmp, "big.pem")
        with open(big, "wb") as fh:
            fh.truncate(tls.MAX_FILE_BYTES + 1)
        paths.append(("ca_unreadable", big))
        if sys.platform != "win32":
            fifo = os.path.join(tmp, "fifo")
            os.mkfifo(fifo)
            paths += [("ca_unreadable", "/dev/zero"), ("ca_unreadable", fifo)]
        for kind, path in paths:
            for args in ({"ca": path}, {"cert": path, "key": path}):
                try:
                    tls.tls_context(server_side=False, **args)
                    raise AssertionError(f"{path} was read")
                except tls.TlsFileError as e:
                    assert e.kind == (kind if "ca" in args else "unreadable"), (path, e.kind)
        from tests import _pki
        cert, key = _pki.TestCA(tmp).issue(tmp, "srv", ["localhost"])
        ctx = tls.tls_context(server_side=True, cert=cert, key=key)
        with open(cert, "rb") as fh:
            assert tls.served_certificate(ctx) == tls.first_certificate(fh.read()) != ""
        assert tls.served_certificate(None) == ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("TLS files: no device, pipe or huge file is read  OK")


async def test_pool_guard():
    lines: list[str] = []
    listener = pool.PoolListener(PortPool("p", "127.0.0.1", 1), lambda: [], lines.append)
    real = netguard.start_server

    async def odd(*_a, **_k):
        raise TypeError("odd")
    netguard.start_server = odd
    try:
        await listener.start()
        assert listener.state == "error" and "odd" in lines[0], lines
    finally:
        netguard.start_server = real
        await listener.stop()
    print("a pool that fails oddly: its own error only  OK")


def test_far_date():
    real = clock.time.gmtime

    def windows(t=None):
        if t is not None and t > 32536850399:
            raise OSError(22, "Invalid argument")
        return real(t)
    clock.time.gmtime = windows
    try:
        assert clock.utc_text(253402300799) == "9999-12-31 23:59:59"
        assert clock.utc_text(0.9) == "1970-01-01 00:00:00"
    finally:
        clock.time.gmtime = real
    print("a date after the year 3000  OK")


def main():
    test_ports_from_sysfs()
    test_late_link()
    test_tls_files()
    asyncio.run(test_pool_guard())
    test_far_date()
    print("\nPASS: files and names the engine reads")


if __name__ == "__main__":
    main()
