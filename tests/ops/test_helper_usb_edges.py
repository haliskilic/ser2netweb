"""The helper's USB/IP lending at its edges (ser2netweb/helper/usb.py), next to
tests/can/test_can_helper_usb.py's whole flows: a small sysfs tree in a temporary folder
and a stand-in kernel that does what it is told with each write (or fails it), so each
check takes one step out of the kernel's hands:

  * sysfs reading: no devices folder, a device without idVendor, a usbip_status or a
    number that is no number, a device folder that is gone - nothing raises, defaults
    come back; addresses compare canonically (IPv4-mapped IPv6 as IPv4, a scope id
    dropped, anything else "");
  * write_attr writes exactly the value (no newline) and never through a symlink;
  * usb.export refusals before anything is touched: a peer that is no address, a
    descriptor that is no socket (closed by the helper), a socket that is not connected,
    a device itself attached over USB/IP, a device bound to usbip-host by something else;
  * a bind usbip-host doesn't finish (usbip_status not 1) and a connection the stub
    doesn't take (status stays 1): refused with the status, the device back to its own
    driver, nothing lent, the helper's copy of the connection closed;
  * giving back when the kernel resists: usbip_sockfd -1 or rebind failing, the status
    staying 2, no driver taking the device after drivers_probe - each logged, the next
    steps still run, and the device's own driver is told to bind it; a failing unbind is
    logged too;
  * usb.status lists a lent device that was unplugged as not present; usb.renew of a
    device not lent out or under another lease is refused; usb.release of a device bound
    to usbip-host that the allow-list does not name is refused;
  * the watcher keeps watching when a look fails (logged).

Run: python3 tests/ops/test_helper_usb_edges.py   (Linux; binds a TCP port on 127.0.0.1)
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

if not sys.platform.startswith("linux"):
    print("SKIP the helper's USB/IP lending: the helper is a Linux service")
    print("\nPASS: helper USB/IP edges (skipped)")
    raise SystemExit(0)

from ser2netweb.helper import daemon, usb  # (Linux only)

UID = os.getuid()
TMP = tempfile.mkdtemp(prefix="s2n_husb_")
LEAF = {"idVendor": "0bfd", "idProduct": "0117", "serial": "012345", "bDeviceClass": "00",
        "busnum": "1", "devnum": "5", "speed": "480", "bConfigurationValue": "1",
        "bNumInterfaces": "1"}
PEER = daemon.Peer(99, UID, os.getgid())


class Kernel:
    """sysfs under `root` (bus/usb/devices -> devices/...), and what usbip-host and the
    driver core do with a write - unless `ignore` names the write (nothing happens) or
    `fail` does (OSError with that errno)."""

    def __init__(self, name: str):
        self.root = os.path.join(TMP, name)
        self.writes: list[tuple[str, str]] = []
        self.fail: dict[str, int] = {}
        self.ignore: set[str] = set()
        self.home: dict[str, str] = {}       # busid -> its own driver
        self.bind_status = 1                 # usbip_status after usbip-host's bind
        os.makedirs(self.p("bus/usb/devices"))
        for drv in ("usb", "usbip-host"):
            os.makedirs(self.p(f"bus/usb/drivers/{drv}"))
        for f in ("match_busid", "bind", "unbind", "rebind"):
            self._put(self.p(f"bus/usb/drivers/usbip-host/{f}"), "")
        self._put(self.p("bus/usb/drivers_probe"), "")
        self.match: list[str] = []

    def p(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/"))

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.root).replace(os.sep, "/")

    @staticmethod
    def _put(path: str, text: str) -> None:
        with open(path + ".new", "w") as fh:
            fh.write(text)
        os.replace(path + ".new", path)

    def dev(self, busid: str) -> str:
        return self.p(f"devices/pci0000:00/usb1/{busid}")

    def plug(self, busid: str, attrs: dict, driver: str = "usb", where: str = "") -> None:
        d = self.p(f"devices/{where}/{busid}") if where else self.dev(busid)
        os.makedirs(d)
        for k, v in attrs.items():
            self._put(os.path.join(d, k), v + "\n")
        os.symlink(d, self.p(f"bus/usb/devices/{busid}"))
        self.home[busid] = driver
        if driver:
            self.set_driver(busid, driver)

    def driver(self, busid: str) -> str:
        try:
            return os.path.basename(os.readlink(os.path.join(self.p(f"bus/usb/devices/{busid}"),
                                                             "driver")))
        except OSError:
            return ""

    def set_driver(self, busid: str, drv: str) -> None:
        d = os.path.realpath(self.p(f"bus/usb/devices/{busid}"))
        old = self.driver(busid)
        if old:
            os.unlink(os.path.join(d, "driver"))
            os.unlink(self.p(f"bus/usb/drivers/{old}/{busid}"))
        if drv:
            os.symlink(self.p(f"bus/usb/drivers/{drv}"), os.path.join(d, "driver"))
            os.symlink(d, self.p(f"bus/usb/drivers/{drv}/{busid}"))

    def set_status(self, busid: str, value) -> None:
        path = os.path.join(self.p(f"bus/usb/devices/{busid}"), "usbip_status")
        if value is None:
            if os.path.exists(path):
                os.unlink(path)
        else:
            self._put(path, f"{value}\n")

    def write(self, path: str, text: str) -> None:
        rel = self.rel(path)
        self.writes.append((rel, text))
        if rel in self.fail:
            raise OSError(self.fail[rel], os.strerror(self.fail[rel]))
        if rel in self.ignore:
            return
        parts = rel.split("/")
        if rel == "bus/usb/drivers/usbip-host/match_busid":
            verb, busid = text.split(" ", 1)
            self.match = [b for b in self.match if b != busid] + ([busid] if verb == "add" else [])
            self._put(path, " ".join(self.match) + "\n")
        elif rel == "bus/usb/drivers/usbip-host/bind":
            self.set_driver(text, "usbip-host")
            self.set_status(text, self.bind_status)
        elif rel == "bus/usb/drivers/usbip-host/unbind":
            self.set_driver(text, "")
            self.set_status(text, None)
        elif rel in ("bus/usb/drivers/usbip-host/rebind", "bus/usb/drivers_probe"):
            self.set_driver(text, self.home[text])
        elif parts[:3] == ["bus", "usb", "drivers"] and parts[4] == "unbind":
            self.set_driver(text, "")
        elif parts[:3] == ["bus", "usb", "drivers"] and parts[4] == "bind":
            self.set_driver(text, parts[3])
        elif parts[-1] == "usbip_sockfd":
            self.set_status(parts[3], 1 if text == "-1" else 2)

    def take(self) -> list[tuple[str, str]]:
        out, self.writes = self.writes, []
        return out


def write_allow(entries) -> str:
    path = os.path.join(TMP, f"allow{len(os.listdir(TMP))}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"usb": entries}, fh)
    os.chmod(path, 0o644)
    return path


def lending(k: Kernel, entries=("0bfd:0117:012345",), wait_s: float = 0.2):
    logs: list[str] = []
    h = daemon.Helper(os.path.join(TMP, "unused.sock"), write_allow(list(entries)),
                      allowed_uids=(UID,), owner=UID, log=logs.append, sysfs=k.root, ip="",
                      ethtool="")
    lent = usb.UsbLending(h, usb.UsbSysfs(k.root, write=k.write), wait_s=wait_s)
    h.usb = lent
    return h, lent, logs


class Conn:
    """A connected TCP pair on 127.0.0.1: `client` stays the test's; fd() is a copy of the
    helper's end to pass along (the helper closes what it is given)."""

    def __init__(self):
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            self.client = socket.create_connection(srv.getsockname(), timeout=5)
            self.server, _ = srv.accept()

    def fd(self) -> int:
        return os.dup(self.server.fileno())

    def close(self):
        self.client.close()
        self.server.close()


def refusal(fn, *args, code: str, contains: str = ""):
    try:
        fn(*args)
    except daemon.Refusal as r:
        assert r.code == code and contains in r.detail, (code, contains, r.code, r.detail)
        return r.detail
    raise AssertionError(f"not refused ({code}: {contains})")


def closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError as e:
        return e.errno == errno.EBADF
    return False


def export_req(fds, **over):
    args = {"op": "usb.export", "busid": "1-2", "vid": "0bfd", "pid": "0117",
            "serial": "012345", "peer": "127.0.0.1", "seconds": 60, "lease": "L1", **over}
    return daemon.Request("usb.export", args, PEER, list(fds))


def test_sysfs_reading():
    k = Kernel("read")
    s = usb.UsbSysfs(os.path.join(TMP, "no-sysfs"))
    assert s.busids() == [] and s.interfaces("1-2") == [] and s.bound_to_usbip_host() == []
    s = usb.UsbSysfs(k.root, write=k.write)
    k.plug("1-2", dict(LEAF, usbip_status="busy", bcdDevice="zz", devnum="?"))
    k.plug("1-3", {"idVendor": "0bfd"})
    os.unlink(os.path.join(k.dev("1-3"), "idVendor"))
    k._put(os.path.join(k.dev("1-3"), "idProduct"), "0117\n")
    assert s.busids() == ["1-2"], "a folder without idVendor is no device"
    assert s.identity("1-3") is None, "no idVendor: no identity"
    assert s.status("1-2") is None, "a usbip_status that is no number"
    rec = s.record("1-2")
    assert rec["bcdDevice"] == 0 and rec["devnum"] == 0 and rec["busnum"] == 1, rec
    assert rec["idVendor"] == 0x0bfd and rec["speed"] == 3 and rec["interfaces"] == [[0, 0, 0]]
    assert s.interfaces("9-9") == [], "a device that is gone"

    assert usb.canonical_ip("::ffff:10.0.0.7") == "10.0.0.7"
    assert usb.canonical_ip("fe80::1%eth0") == "fe80::1"
    assert usb.canonical_ip("2001:DB8::0001") == "2001:db8::1"
    for bad in ("", "host.example", "10.0.0.300", "1.2.3.4:80"):
        assert usb.canonical_ip(bad) == "", bad

    target = os.path.join(TMP, "attr")
    open(target, "w").close()
    usb.write_attr(target, "add 1-2")
    with open(target, "rb") as fh:
        assert fh.read() == b"add 1-2", "exactly the value, no newline"
    link = os.path.join(TMP, "attr-link")
    os.symlink(target, link)
    try:
        usb.write_attr(link, "x")
        raise AssertionError("written through a symlink")
    except OSError as e:
        assert e.errno == errno.ELOOP, e
    print("sysfs: missing folders, no idVendor, odd numbers -> defaults; canonical addresses; "
          "write_attr exact and never through a symlink  OK")


def test_export_refusals():
    k = Kernel("refuse")
    k.plug("1-2", LEAF)
    k.plug("3-1", LEAF, where="platform/vhci_hcd.0/usb3")
    k.plug("1-5", LEAF, driver="usbip-host")
    k.set_status("1-5", 1)
    h, lent, _logs = lending(k, entries=("0bfd:0117",))
    conn = Conn()
    try:
        fd = conn.fd()
        refusal(lent.export, export_req([fd], peer="the-client"), code="invalid",
                contains="peer must be the client's IP address")
        os.close(fd)

        r, w = os.pipe()
        os.close(w)
        refusal(lent.export, export_req([r]), code="invalid",
                contains="needs a socket passed along")
        assert closed(r), "the descriptor that is no socket is closed"

        loose = socket.socket()
        lfd = os.dup(loose.fileno())
        loose.close()
        refusal(lent.export, export_req([lfd]), code="invalid", contains="is not connected")
        assert closed(lfd), "the helper's copy is closed"

        fd = conn.fd()
        refusal(lent.export, export_req([fd], busid="3-1"), code="not_permitted",
                contains="3-1 is itself attached over USB/IP")
        assert closed(fd)
        fd = conn.fd()
        refusal(lent.export, export_req([fd], busid="1-5"), code="busy",
                contains="1-5 is bound to usbip-host by something else")
        assert closed(fd)
        assert k.take() == [] and lent.exports == {}, "nothing touched, nothing lent"
    finally:
        conn.close()
    print("export refused before anything is touched: no address, no socket (closed), not "
          "connected, attached over USB/IP, usbip-host's already  OK")


def test_bind_and_take_failures():
    k = Kernel("binding")
    k.plug("1-2", LEAF)
    h, lent, logs = lending(k)
    conn = Conn()
    try:
        # usbip-host takes the device but reports an error (3), never available
        k.bind_status = 3
        fd = conn.fd()
        detail = refusal(lent.export, export_req([fd]), code="failed")
        assert detail == "1-2: usbip-host took it but its usbip_status is 3, not 1 (available).", \
            detail
        assert closed(fd) and lent.exports == {} and k.driver("1-2") == "usb"
        assert [w for w, _ in k.take()] == [
            "bus/usb/drivers/usb/unbind", "bus/usb/drivers/usbip-host/match_busid",
            "bus/usb/drivers/usbip-host/bind",
            # given back: unbind, match_busid del, rebind (usbip-host had it)
            "bus/usb/drivers/usbip-host/unbind", "bus/usb/drivers/usbip-host/match_busid",
            "bus/usb/drivers/usbip-host/rebind"]

        # bound fine, but the stub doesn't take the connection (status stays 1)
        k.bind_status = 1
        k.ignore.add("bus/usb/devices/1-2/usbip_sockfd")
        fd = conn.fd()
        detail = refusal(lent.export, export_req([fd]), code="failed")
        assert detail == "1-2: usbip-host did not take the connection (usbip_status 1).", detail
        assert closed(fd) and lent.exports == {} and k.driver("1-2") == "usb"
        writes = k.take()
        assert writes[3][0] == "bus/usb/devices/1-2/usbip_sockfd" and writes[3][1].isdigit()
        assert writes[-1] == ("bus/usb/drivers/usbip-host/rebind", "1-2"), writes
        assert k.match == [], "match_busid is clean again"
        assert not [line for line in logs if "1-2" in line], logs  # (given back cleanly)
    finally:
        conn.close()
    print("a bind that never becomes available, a connection the stub doesn't take: refused "
          "with the status, the device back to its driver, nothing lent  OK")


def test_give_back_when_the_kernel_resists():
    k = Kernel("resist")
    k.plug("1-2", LEAF, driver="usb")
    h, lent, logs = lending(k, wait_s=0.1)
    k.set_driver("1-2", "usbip-host")
    k.set_status("1-2", 2)
    k.match = ["1-2"]
    k.fail["bus/usb/devices/1-2/usbip_sockfd"] = errno.EIO
    k.fail["bus/usb/drivers/usbip-host/rebind"] = errno.ENODEV
    k.ignore.add("bus/usb/drivers_probe")
    assert lent.give_back("1-2", "usb") == "usb"
    assert [w for w, _ in k.take()] == [
        "bus/usb/devices/1-2/usbip_sockfd", "bus/usb/drivers/usbip-host/unbind",
        "bus/usb/drivers/usbip-host/match_busid", "bus/usb/drivers/usbip-host/rebind",
        "bus/usb/drivers_probe", "bus/usb/drivers/usb/bind"]
    assert logs == ["usb: 1-2: usbip_sockfd -1: Input/output error",
                    "usb: 1-2: usbip_status still 2 after 0.1 s; unbinding it anyway",
                    "usb: 1-2: usbip-host rebind: No such device"], logs

    # an unbind usbip-host refuses: logged, the rest still tried
    logs.clear()
    k.fail = {"bus/usb/drivers/usbip-host/unbind": errno.EBUSY}
    k.ignore = {"bus/usb/drivers/usbip-host/rebind"}
    k.set_driver("1-2", "usbip-host")
    k.set_status("1-2", 1)
    assert lent.give_back("1-2", "usb") == "usbip-host", "still usbip-host's"
    assert logs == ["usb: 1-2: usbip-host unbind: Device or resource busy"], logs
    assert ("bus/usb/drivers/usbip-host/match_busid", "del 1-2") in k.take()
    print("giving back against a resisting kernel: each failed step logged, the next ones "
          "run, the device's own driver binds it at the end  OK")


def test_status_renew_release():
    k = Kernel("state")
    k.plug("1-2", LEAF)
    k.plug("1-7", dict(LEAF, idVendor="046d", idProduct="c077", serial=""), driver="usbip-host")
    k.set_status("1-7", 1)
    h, lent, _logs = lending(k)
    exp = usb.Export("2-4", "0bfd", "0117", "012345", "usb", "10.0.0.9", time.time() + 60,
                     time.time(), lease="L9", bus="bus1", user="ayse", name="leaf")
    lent.exports["2-4"] = exp
    st = lent.status()
    gone = [d for d in st["devices"] if d["busid"] == "2-4"]
    assert gone == [{"busid": "2-4", "vid": "0bfd", "pid": "0117", "serial": "012345",
                     "present": False, "export": exp.view()}], gone
    assert [d["busid"] for d in st["devices"]] == ["1-2", "2-4"], "the mouse is not listed"

    refusal(lent.renew, "1-2", "L1", 60, code="not_found", contains="1-2 is not lent out")
    refusal(lent.renew, "2-4", "other", 60, code="busy", contains="under another lease")
    until = lent.renew("2-4", "L9", 120)["until"]
    assert abs(until - (time.time() + 120)) < 5 and exp.until == until

    reply = h.handle(json.dumps({"id": 3, "op": "usb.release", "busid": "1-7"}).encode(), [], PEER)
    assert reply["ok"] is False and reply["error"] == "not_permitted" and \
        reply["detail"].startswith("1-7 is not on the helper's allow-list"), reply
    assert k.driver("1-7") == "usbip-host" and k.take() == [], "left alone"
    print("status: a lent device unplugged shows as not present; renew refusals; release of "
          "a device the allow-list doesn't name refused  OK")


def test_watcher_survives_a_failed_look():
    k = Kernel("watch")
    h, _lent, logs = lending(k)

    class Broken(usb.UsbSysfs):
        def bound_to_usbip_host(self):
            raise RuntimeError("sysfs went away")
    lent = usb.UsbLending(h, Broken(k.root, write=k.write), watch_s=0.02)
    lent.start()
    try:
        deadline = time.monotonic() + 10
        while logs.count("usb: the watcher failed: RuntimeError: sysfs went away") < 2:
            assert time.monotonic() < deadline, logs
            time.sleep(0.02)
        assert lent._thread.is_alive(), "it keeps watching"
    finally:
        lent.stop()
    assert not lent._thread.is_alive()
    print("the watcher: a look that fails is logged, the watch goes on  OK")


def test_device_that_stays_bound():
    """A device that can't be taken back from usbip-host (its files are read-only) is tried
    again after a growing pause, not at every look (each try holds the lock every other op
    waits for); said once, and not reported as given back."""
    k = Kernel("stuck")
    k.plug("1-2", LEAF, driver="usb")
    k.set_driver("1-2", "usbip-host")
    k.set_status("1-2", 1)
    for name in ("unbind", "match_busid", "rebind"):
        k.fail[f"bus/usb/drivers/usbip-host/{name}"] = errno.EROFS
    _h, lent, logs = lending(k, wait_s=0.02)
    tries = 0
    for _look in range(20):
        assert lent.check() == [], "not given back"
        tries += bool(k.take())
    assert tries == 1, (tries, len(logs))
    assert not lent.ended and not [ln for ln in logs if ln.startswith("usb: 1-2 given back")], logs
    said = [ln for ln in logs if "could not be given back" in ln]
    assert len(said) == 1 and "still bound to usbip-host" in said[0], logs
    pauses = []
    for _ in range(9):
        lent.stuck["1-2"] = (0.0, lent.stuck["1-2"][1])   # (its pause is over)
        lent.check()
        assert k.take(), "tried again"
        pauses.append(lent.stuck["1-2"][1])
    assert pauses[0] == 2 * usb.RETRY_S[0] and pauses[-1] == usb.RETRY_S[1], pauses
    assert len([ln for ln in logs if "could not be given back" in ln]) == 1, logs[-3:]
    # once it can be written again it goes back, and is reported
    k.fail = {}
    lent.stuck["1-2"] = (0.0, usb.RETRY_S[1])
    assert lent.check() == [("1-2", "bound to usbip-host with no lending")]
    assert k.driver("1-2") == "usb" and len(lent.ended) == 1
    lent.check()
    assert not lent.stuck
    print("a device that can't be given back: tried again after a growing pause, said once  OK")


def test_status_while_exports_change():
    """usb.status while another connection's export begins or ends."""
    k = Kernel("changing")
    _h, lent, _logs = lending(k)

    def export(busid):
        return usb.Export(busid, "0bfd", "0117", "1", "usb", "10.0.0.9", time.time() + 60,
                          time.time())
    for busid in ("2-1", "2-2", "2-3"):
        lent.exports[busid] = export(busid)
    present = lent.sysfs.present

    def ends_meanwhile(busid):
        lent.exports.pop("2-3", None)
        lent.exports["2-9"] = export("2-9")
        return present(busid)
    lent.sysfs.present = ends_meanwhile
    assert [d["busid"] for d in lent.status()["devices"]] == ["2-1", "2-2", "2-3"]
    print("usb.status answers while lendings begin and end  OK")


def main():
    try:
        test_sysfs_reading()
        test_export_refusals()
        test_bind_and_take_failures()
        test_give_back_when_the_kernel_resists()
        test_status_renew_release()
        test_watcher_survives_a_failed_look()
        test_device_that_stays_bound()
        test_status_while_exports_change()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("\nPASS: helper USB/IP edges")


if __name__ == "__main__":
    main()
