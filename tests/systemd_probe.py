"""Runs inside the systemd unit's sandbox (tests/systemd_smoke.sh, a oneshot copy of
packaging/systemd/ser2netweb.service with only ExecStart= and Type= changed) and checks what ser2netweb
needs there:
- the sandbox is in force: /proc/net is hidden (ProcSubset=pid), no capability;
- the network interfaces are still listed by name (psutil over netlink, without
  /proc/net/dev), so the bind-IP pickers offer the LAN addresses and the cluster beacons go
  to each interface's directed broadcast, not only to 255.255.255.255;
- a system call the filter denies (chown) fails with EPERM instead of killing the
  process (SystemCallErrorNumber=EPERM), so does setting the clock, and the open-file limit can be raised (prlimit64).
- no device rule keeps character devices closed: opening one (a serial port of the machine,
  /dev/fuse, /dev/net/tun) never fails with EPERM, which only such a rule gives (a file
  mode gives EACCES, a port without hardware EIO).
Exit status 0 when all of it holds; the output goes to the journal.

Not a test of its own (tests/run_all.py doesn't run it): python3 tests/systemd_probe.py
"""
import errno
import os
import resource
import sys
import tempfile
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path[:0] = [os.path.join(ROOT, "lib"), ROOT]

from ser2netweb.engine import cluster, netinfo  # (after the path above)


def check_devices() -> None:
    tried = []
    for dev in ("/dev/ttyS0", "/dev/ttyAMA0", "/dev/fuse", "/dev/net/tun"):
        if not os.path.exists(dev):
            continue
        try:
            os.close(os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK))
            tried.append(f"{dev} opened")
        except OSError as e:
            assert e.errno != errno.EPERM, f"{dev} is closed by a device rule of the unit: {e}"
            tried.append(f"{dev}: {e.strerror}")
    print(f"no device rule in the way: {', '.join(tried) or 'no device to try'}  OK")


def main() -> int:
    assert not os.path.exists("/proc/net/dev"), "ProcSubset=pid is not in force"
    with open("/proc/self/status", encoding="ascii") as fh:
        caps = {k: v.strip() for k, v in (ln.split(":", 1) for ln in fh) if k.startswith("Cap")}
    assert int(caps["CapEff"], 16) == 0, f"capabilities: {caps}"
    print(f"sandbox: /proc/net hidden, uid {os.getuid()}, no capabilities  OK")

    assert netinfo.psutil is not None, "psutil is not importable from lib/"
    nics = netinfo._nic_addresses()
    assert nics and all(name for name, _ip in nics), f"interfaces: {nics}"
    picker = [c["value"] for c in netinfo.list_ip_candidates() if c["kind"] == "lan"]
    assert picker, "the bind-IP picker lists no LAN address"
    beacons = cluster.ClusterDiscovery._broadcast_addrs()
    assert len(beacons) > 1, f"beacons only to {beacons}"
    print(f"interfaces {nics}, beacons to {beacons}  OK")

    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        os.chown(path, -1, -1)  # in @privileged's @chown: denied by the filter
        raise AssertionError("chown was allowed: the system call filter is not in force")
    except PermissionError:
        pass
    finally:
        os.remove(path)
    try:
        time.clock_settime(time.CLOCK_REALTIME, time.time())
        raise AssertionError("the clock could be set")
    except PermissionError:
        pass
    check_devices()
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.prlimit(0, resource.RLIMIT_NOFILE, (min(hard, max(soft, 4096)), hard))
    print("a denied call (chown) raised PermissionError; prlimit raised the open-file "
          f"limit to {resource.getrlimit(resource.RLIMIT_NOFILE)[0]}  OK")
    print("PASS: systemd sandbox probe")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
