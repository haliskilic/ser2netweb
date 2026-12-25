"""What the ports page and a failed open say about a serial port, at the edges
(ser2netweb/engine/portdiag.py).

Checked:
  * which mapping holds a port: by its device number on POSIX (another name of the same
    tty finds it), a closed port no longer counts, a stand-in port object that can't be
    weakly referenced is simply not remembered (no error);
  * a UUCP lock's process: alive when it can't be signalled for lack of permission
    (another user's), gone when the system says no such process or refuses otherwise;
    its name is "" where /proc can't tell it;
  * "no access" hints when the account or group databases don't know this process's
    user (a container's numeric uid), or can't list its groups: the device's group and
    the numeric user are still named;
  * the console list, ModemManager's udev data and access() when they can't be read: no
    warning, no failure (an access check of a name that can't be a path: unknown).

Run: python3 tests/serial/test_portdiag_unit.py   (the tty parts: POSIX)
"""
import errno
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the checkout and ./lib on sys.path)

from ser2netweb.engine import portdiag


class Port:
    def __init__(self, fd):
        self.fd = fd
        self.is_open = True

    def fileno(self):
        return self.fd


class SlotPort:
    """A port object that can't be weakly referenced (no __weakref__ slot)."""

    __slots__ = ("fd", "is_open")

    def __init__(self, fd):
        self.fd = fd
        self.is_open = True

    def fileno(self):
        return self.fd


def test_holder_by_device_number():
    if os.name != "posix":
        port = Port(-1)
        portdiag.opened(port, "com-mapping", "com7")
        assert portdiag.holder("\\\\.\\COM7") == "com-mapping", "Windows: by its COM name"
        port.is_open = False
        assert portdiag.holder("COM7") == ""
        portdiag.opened(SlotPort(-1), "slots", "COM8")
        assert portdiag.holder("COM8") == ""
        print("holder (Windows): by the COM name, closed ports no longer count  OK")
        return
    master, slave = os.openpty()
    folder = tempfile.mkdtemp(prefix="s2n_portdiag_")
    try:
        name = os.ttyname(slave)
        link = os.path.join(folder, "by-id-link")
        os.symlink(name, link)
        port = Port(slave)
        portdiag.opened(port, "plc-line", name)
        assert portdiag.holder(link) == "plc-line", "another name of the same tty finds it"
        port.is_open = False
        assert portdiag.holder(name) == "", "a closed port is held by nobody"
        slotted = SlotPort(slave)
        portdiag.opened(slotted, "slots", name)  # no weak reference possible: not kept
        assert portdiag.holder(name) == ""
        portdiag.opened(SimpleNamespace(fileno=lambda: -1), "bad-fd", name)  # fstat fails
        assert portdiag.holder(name) == ""
        assert portdiag.holder(os.path.join(folder, "missing")) == "", "no device: nobody"
        note = portdiag.explain(OSError(errno.EBUSY, "busy"), link)
        assert note is not None and note.kind in ("exclusive", "uucp"), note
    finally:
        os.close(master)
        os.close(slave)
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    print("holder: by device number under any name, closed ports and stand-ins without weak "
          "references don't count  OK")


def test_lock_process_checks():
    if os.name == "posix":  # (Windows' os.kill would end the process: never called there)
        assert portdiag._alive(os.getpid()) is True
    with mock.patch.object(portdiag.os, "kill",
                           side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
        assert portdiag._alive(4242) is True, "another user's process: alive"
    with mock.patch.object(portdiag.os, "kill",
                           side_effect=ProcessLookupError(errno.ESRCH, "No such process")):
        assert portdiag._alive(4242) is False
    with mock.patch.object(portdiag.os, "kill", side_effect=OSError(errno.EINVAL, "Invalid")):
        assert portdiag._alive(4242) is False, "any other refusal: not taken as alive"
    assert portdiag._program(2 ** 22 + 12345) == "", "no such process (or no /proc): no name"
    if sys.platform.startswith("linux"):
        with open("/proc/self/comm", encoding="utf-8") as fh:
            assert portdiag._program(os.getpid()) == fh.read().strip()
    folder = tempfile.mkdtemp(prefix="s2n_lock_")
    try:
        lock = os.path.join(folder, "LCK..ttyS9")
        with open(lock, "w", encoding="ascii") as fh:
            fh.write(f"{os.getpid():10d}\n")
        assert portdiag._lock_pid(lock) is None, "this process's own lock is not another's"
        with open(lock, "wb") as fh:
            fh.write((2 ** 22 + 99).to_bytes(4, sys.byteorder))
        assert portdiag._lock_pid(lock) == 2 ** 22 + 99, "the old binary form"
        for data, pid in ((b"04242 minicom hk\n", 4242),            # minicom
                          (b"      4242\tser2net\n", 4242),        # classic ser2net
                          (b"      4242\n", 4242), (b"4242", 4242),
                          (b"not a pid at all", None), (b"4242abc\n", None), (b"", None),
                          (b"9" * 25 + b"\n", None), (b"4294967296 x\n", None)):
            with open(lock, "wb") as fh:
                fh.write(data)
            assert portdiag._lock_pid(lock) == pid, (portdiag._lock_pid(lock), data)
        with mock.patch.object(portdiag, "LOCK_DIRS", (folder,)), \
                mock.patch.object(portdiag, "_alive", lambda pid: True), \
                mock.patch.object(portdiag, "_program", lambda pid: ""):
            with open(lock, "w", encoding="ascii") as fh:
                fh.write("      4242\n")
            held = portdiag.uucp_lock(os.path.join(folder, "ttyS9"))
            assert held == portdiag.UucpLock(lock, 4242, ""), held
            assert held.describe() == f"PID 4242 has locked it with a UUCP lock file ({lock})"
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    print("UUCP locks: another user's process is alive, an error is not; no name without "
          "/proc; the old binary form, our own pid and junk  OK")


def test_no_access_with_unknown_user():
    if os.name != "posix":
        print("SKIP: owners and groups of a device are POSIX's")
        return
    import grp
    import pwd

    folder = tempfile.mkdtemp(prefix="s2n_access_")
    device = os.path.join(folder, "ttyFAKE0")
    with open(device, "w", encoding="ascii"):
        pass
    real_stat = os.stat
    foreign_gid = 4_000_123  # a group this process is not in (and nobody's name for it)
    assert foreign_gid not in os.getgroups() and foreign_gid != os.getegid()

    def fake_stat(path, *a, **k):
        st = real_stat(path, *a, **k)
        if path == device:
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                   st.st_uid + 1, foreign_gid, st.st_size, 0, 0, 0))
        return st

    def no_user(uid):
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    def no_list(user, base):
        raise OSError(errno.EIO, "the directory service does not answer")

    try:
        with mock.patch.object(portdiag.os, "stat", fake_stat), \
                mock.patch.object(pwd, "getpwuid", no_user), \
                mock.patch.object(portdiag.os, "getgrouplist", no_list, create=True):
            note = portdiag.explain(OSError(errno.EACCES, "Permission denied"), device)
        uid = str(os.geteuid())
        if note.kind == "container_group":
            assert note.args == (device, str(foreign_gid), foreign_gid), note
        else:
            assert note == portdiag.Note("group", (device, str(foreign_gid), foreign_gid, uid)), \
                note
            assert f"usermod -aG {foreign_gid} {uid}" in note.text(), \
                note.text()
        with mock.patch.object(portdiag.os, "stat", fake_stat), \
                mock.patch.object(portdiag.os, "getgrouplist", side_effect=KeyError("x"),
                                  create=True):
            note = portdiag.explain(OSError(errno.EPERM, "Operation not permitted"), device)
        assert note.kind in ("group", "container_group"), note
        try:
            grp.getgrgid(foreign_gid)
        except KeyError:
            assert note.args[1] == str(foreign_gid), "an unknown group: its number"
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    assert portdiag.explain(OSError(errno.EACCES, "denied"), "/nonexistent/ttyX") is None
    print("no access: an unknown user is named by its number, groups that can't be listed "
          "count as not listed  OK")


def test_unreadable_sources_say_nothing():
    with mock.patch.object(portdiag, "CONSOLE_ACTIVE", "/nonexistent/s2n/console/active"):
        assert portdiag.active_consoles() == frozenset()
        assert portdiag.port_warnings("/nonexistent/ttyS2N9") == []
    assert portdiag._mm_ignores("/nonexistent/ttyACM9") is False
    assert portdiag.access("/dev/tty\0ACM0") is None, "a name that can't be a path: unknown"
    if sys.platform.startswith("linux"):
        folder = tempfile.mkdtemp(prefix="s2n_console_")
        try:
            active = os.path.join(folder, "active")
            with open(active, "w", encoding="ascii") as fh:
                fh.write("tty0 ttyS0\n")
            with mock.patch.object(portdiag, "CONSOLE_ACTIVE", active):
                assert portdiag.active_consoles() == frozenset({"tty0", "ttyS0"})
        finally:
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
    print("console list, udev data, access(): unreadable or impossible -> nothing said  OK")


def main():
    test_holder_by_device_number()
    test_lock_process_checks()
    test_no_access_with_unknown_user()
    test_unreadable_sources_say_nothing()
    print("\nPASS: port diagnostics at the edges")


if __name__ == "__main__":
    main()
