"""The helper's USB/IP ops (ser2netweb/helper/usb.py) on a sysfs tree in a temporary folder,
with a stand-in for the kernel that does what usbip-host and the driver core do with each
write (its rules are those of drivers/usb/usbip/stub_main.c, stub_dev.c and
drivers/base/bus.c), through a helper serving on a Unix socket and the real client:

  * the allow-list's "usb" entries (VID:PID, VID:PID:serial; anything else left out);
  * usb.status lists the allow-listed devices only: identity, driver, usbip_status, the
    interfaces and the CAN interface they made, the USB/IP device record as usbipd reads
    it (hex and decimal attributes, speed, path, the interfaces' classes);
  * usb.export: the writes in usbip bind's order (driver unbind, match_busid add, usbip-host
    bind) and then the socket's number to usbip_sockfd, every value without a trailing
    newline; the connection gets SO_KEEPALIVE (15/5/4), TCP_USER_TIMEOUT 30 s, TCP_NODELAY
    and is blocking; the helper keeps no descriptor; usbip_status 1 -> 2;
  * refusals: a device not on the allow-list, another identity than asked, a connection
    from another address than the lease's, no or a non-TCP socket, a hub, usbip-host not
    loaded, a device lent out already; a failed bind gives the device back to its driver;
  * usb.release / the watcher: usbip_sockfd -1 when in use, usbip-host unbind, match_busid
    del, rebind -> the device's own driver and its CAN interface are back; it happens when
    ser2netweb asks (a wrong lease refused), when the time is over, when the client went
    away (usbip_status back to 1), on a stub error (3), on unplugging (no rebind; plugged in
    again it goes to its own driver and can be lent again); usb.renew moves the end; what
    usb.release gives back while the watcher looks is not given back (or ended) once more,
    nor taken for a device bound to usbip-host with no lending;
  * at the start: an allow-listed device left bound to usbip-host is given back, one of
    another kind is left alone; rebind is never written for a device usbip-host did not
    take since it was plugged in (the stand-in kernel fails the test then).

Run: python3 tests/can/test_can_helper_usb.py   (Linux; binds a TCP port on 127.0.0.1: use
tools' netns runner)
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

if not sys.platform.startswith("linux"):
    print("SKIP the helper's USB/IP ops: the helper is a Linux service")
    print("\nPASS: helper USB/IP (skipped)")
    raise SystemExit(0)

import fcntl  # (Linux only)

from ser2netweb.can import helperclient as hc
from ser2netweb.helper import daemon, usb

UID = os.getuid()
TMP = tempfile.mkdtemp(prefix="s2n_helper_usb_")
LEAF = {"idVendor": "0bfd", "idProduct": "0117", "serial": "012345", "manufacturer": "Kvaser AB",
        "product": "Kvaser Leaf v3", "bcdDevice": "0100", "bDeviceClass": "00",
        "bDeviceSubClass": "00", "bDeviceProtocol": "00", "bConfigurationValue": "1",
        "bNumConfigurations": "1", "bNumInterfaces": " 1", "busnum": "1", "devnum": "5",
        "speed": "480"}
MOUSE = dict(LEAF, idVendor="046d", idProduct="c077", serial="", product="USB Optical Mouse",
             speed="1.5", devnum="7", bNumInterfaces=" 1")
HUB = dict(LEAF, idVendor="05e3", idProduct="0610", serial="", product="USB2.0 Hub",
           bDeviceClass="09", devnum="9")


class FakeKernel:
    """sysfs under `root` and what the kernel does with a write to it."""

    def __init__(self, root: str, usbip_host: bool = True) -> None:
        self.root = root
        self.writes: list[tuple[str, str]] = []
        self.table: dict[str, str] = {}        # usbip-host's busid table: added/alloc/other/removed
        self.sockets: dict[str, socket.socket] = {}   # the stub's reference to a connection
        self.detach_first: dict[str, bool] = {}   # the client goes away just before a -1
        self.fail_bind = False
        self.intf_drivers: dict[str, tuple[str, str]] = {}
        self.claimed: set[str] = set()   # bus ids usbip-host took since they were plugged in
        self.lock = threading.Lock()
        os.makedirs(self.p("bus/usb/devices"))
        for drv in ("usb", "kvaser_usb", "usbhid", "hub"):
            self._driver(drv)
        if usbip_host:
            self.load_usbip_host()
        open(self.p("bus/usb/drivers_probe"), "w").close()

    # --- the tree -------------------------------------------------------------------
    def p(self, rel: str) -> str:
        return os.path.join(self.root, rel)

    def _driver(self, name: str) -> None:
        d = self.p(f"bus/usb/drivers/{name}")
        os.makedirs(d, exist_ok=True)
        for f in ("bind", "unbind"):
            open(os.path.join(d, f), "w").close()

    def load_usbip_host(self) -> None:
        self._driver("usbip-host")
        for f in ("match_busid", "rebind"):
            open(self.p(f"bus/usb/drivers/usbip-host/{f}"), "w").close()
        self._match_file()

    def dev(self, busid: str) -> str:
        return self.p(f"devices/pci0000:00/0000:00:14.0/usb1/{busid}")

    def plug(self, busid: str, attrs: dict, intf_driver: str = "kvaser_usb",
             net: str = "can0", driver: str = "usb") -> None:
        d = self.dev(busid)
        os.makedirs(d)
        for k, v in attrs.items():
            if k == "serial" and not v:
                continue
            with open(os.path.join(d, k), "w") as fh:
                fh.write(v + "\n")
        intf = os.path.join(d, f"{busid}:1.0")
        os.makedirs(intf)
        for k, v in (("bInterfaceClass", "ff"), ("bInterfaceSubClass", "ff"),
                     ("bInterfaceProtocol", "ff"), ("bInterfaceNumber", "00")):
            with open(os.path.join(intf, k), "w") as fh:
                fh.write(v + "\n")
        os.symlink(d, self.p(f"bus/usb/devices/{busid}"))
        self.intf_drivers[busid] = (intf_driver, net)
        if driver:
            self._bind(busid, driver)

    def unplug(self, busid: str) -> None:
        with self.lock:
            drv = self.driver(busid)
            if drv:
                os.unlink(self.p(f"bus/usb/drivers/{drv}/{busid}"))
            sock = self.sockets.pop(busid, None)
            if sock is not None:
                sock.close()
            if self.table.get(busid) == "alloc":
                self.table[busid] = "added"
            self.claimed.discard(busid)
            os.unlink(self.p(f"bus/usb/devices/{busid}"))
            shutil.rmtree(self.dev(busid))

    def driver(self, busid: str) -> str:
        try:
            return os.path.basename(os.readlink(os.path.join(self.dev(busid), "driver")))
        except OSError:
            return ""

    def status(self, busid: str) -> int | None:
        try:
            with open(os.path.join(self.dev(busid), "usbip_status")) as fh:
                return int(fh.read())
        except OSError:
            return None

    @staticmethod
    def _put(path: str, text: str) -> None:
        """A sysfs attribute changes at once for its readers (the helper's watcher reads
        it at any time): never an empty file between the truncation and the write."""
        with open(path + ".new", "w") as fh:
            fh.write(text)
        os.replace(path + ".new", path)

    def _set_status(self, busid: str, value: int) -> None:
        self._put(os.path.join(self.dev(busid), "usbip_status"), f"{value}\n")

    def _match_file(self) -> None:
        names = " ".join(n for n in self.table)
        self._put(self.p("bus/usb/drivers/usbip-host/match_busid"),
                  names + " \n" if names else "\n")

    def _bind(self, busid: str, drv: str) -> None:
        d = self.dev(busid)
        os.symlink(self.p(f"bus/usb/drivers/{drv}"), os.path.join(d, "driver"))
        os.symlink(d, self.p(f"bus/usb/drivers/{drv}/{busid}"))
        intf = os.path.join(d, f"{busid}:1.0")
        if drv == "usbip-host":
            for f in ("usbip_sockfd", "usbip_debug"):
                open(os.path.join(d, f), "w").close()
            self._set_status(busid, 1)
            self.table[busid] = "alloc"
            self.claimed.add(busid)
        else:
            idrv, net = self.intf_drivers[busid]
            os.symlink(self.p(f"bus/usb/drivers/{idrv}"), os.path.join(intf, "driver"))
            if net:
                os.makedirs(os.path.join(intf, "net", net))

    def _unbind(self, busid: str) -> None:
        d = self.dev(busid)
        drv = self.driver(busid)
        os.unlink(os.path.join(d, "driver"))
        os.unlink(self.p(f"bus/usb/drivers/{drv}/{busid}"))
        intf = os.path.join(d, f"{busid}:1.0")
        if os.path.islink(os.path.join(intf, "driver")):
            os.unlink(os.path.join(intf, "driver"))
        shutil.rmtree(os.path.join(intf, "net"), ignore_errors=True)
        if drv == "usbip-host":
            sock = self.sockets.pop(busid, None)
            if sock is not None:
                sock.close()
            for f in ("usbip_sockfd", "usbip_debug", "usbip_status"):
                os.unlink(os.path.join(d, f))
            if self.table.get(busid) == "alloc":
                self.table[busid] = "added"

    def _probe(self, busid: str) -> None:
        """device_attach: the drivers in the order they registered; the generic USB driver
        (usb core's, the first) takes any device no non-generic driver claims by its ids,
        so usbip-host gets a device only through its bind file."""
        self._bind(busid, "usb")

    # --- what the helper does to the kernel -------------------------------------------
    def peer_gone(self, busid: str, error: bool = False) -> None:
        """The client's connection broke: the stub shuts it down and resets the device."""
        with self.lock:
            sock = self.sockets.pop(busid, None)
            if sock is not None:
                sock.close()
            self._set_status(busid, 3 if error else 1)

    def write(self, path: str, text: str) -> None:
        rel = os.path.relpath(path, self.root)
        with self.lock:
            self.writes.append((rel, text))
            if "\n" in text:
                raise OSError(errno.EINVAL, "a trailing newline ends up in the bus id")
            parts = rel.split("/")
            if rel == "bus/usb/drivers_probe":
                if not os.path.isdir(self.dev(text)):
                    raise OSError(errno.ENODEV, "No such device")
                if not self.driver(text):
                    self._probe(text)
                return
            if parts[:3] == ["bus", "usb", "drivers"] and len(parts) == 5:
                drv, attr = parts[3], parts[4]
                if attr == "unbind":
                    if not os.path.isdir(self.dev(text)) or self.driver(text) != drv:
                        raise OSError(errno.ENODEV, "No such device")
                    self._unbind(text)
                elif attr == "bind":
                    if self.driver(text) or not os.path.isdir(self.dev(text)):
                        raise OSError(errno.ENODEV, "No such device")
                    if drv == "usbip-host":
                        if self.table.get(text) != "added" or self.fail_bind:
                            raise OSError(errno.ENODEV, "No such device")
                    self._bind(text, drv)
                elif attr == "match_busid":
                    cmd, _sp, busid = text.partition(" ")
                    if cmd == "add":
                        self.table.setdefault(busid, "added")
                    elif cmd == "del":
                        st = self.table.get(busid)
                        if st is None:
                            raise OSError(errno.ENODEV, "No such device")
                        if st == "other":
                            del self.table[busid]
                        elif st != "added":
                            self.table[busid] = "removed"
                    else:
                        raise OSError(errno.EINVAL, "Invalid argument")
                    self._match_file()
                elif attr == "rebind":
                    if text not in self.table:
                        raise OSError(errno.ENODEV, "No such device")
                    if text not in self.claimed:   # (bid->udev: set when the stub took it)
                        raise AssertionError(f"rebind of {text}, which usbip-host never took "
                                             "since it was plugged in: the kernel would "
                                             "follow a stale pointer")
                    self.table[text] = "other"
                    if self.driver(text):
                        self._unbind(text)
                    self._probe(text)
                    del self.table[text]
                    self._match_file()
                return
            if parts[:3] == ["bus", "usb", "devices"] and parts[-1] == "usbip_sockfd":
                busid = parts[3]
                value = int(text)
                if value != -1:
                    if self.status(busid) != 1:
                        raise OSError(errno.EINVAL, "not ready")
                    if not stat.S_ISSOCK(os.fstat(value).st_mode):
                        raise OSError(errno.EINVAL, "not a socket")
                    self.sockets[busid] = socket.socket(fileno=os.dup(value))
                    self._set_status(busid, 2)
                else:
                    if self.detach_first.pop(busid, False):   # the client went away first
                        self.sockets.pop(busid).close()
                        self._set_status(busid, 1)
                    if self.status(busid) != 2:
                        raise OSError(errno.EINVAL, "not in use")
                    self.sockets.pop(busid).close()
                    self._set_status(busid, 1)   # (the reset, done at once here)
                return
            raise OSError(errno.EACCES, f"the stand-in does not write {rel}")


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def write_allow(data: dict) -> str:
    path = os.path.join(TMP, f"helper-{time.monotonic_ns()}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.chmod(path, 0o644)
    return path


class Running:
    """A helper on a socket in TMP, its USB ops on a FakeKernel's tree."""

    def __init__(self, allow: dict | None = None, usbip_host: bool = True) -> None:
        self.root = tempfile.mkdtemp(dir=TMP)
        self.kernel = FakeKernel(os.path.join(self.root, "sys"), usbip_host)
        self.path = os.path.join(self.root, "helper.sock")
        self.logs: list[str] = []
        self.clock = Clock()
        allow_file = write_allow(allow if allow is not None else {"usb": ["0bfd:0117"]})
        self.helper = daemon.Helper(self.path, allow_file, allowed_uids=(UID,), owner=UID,
                                    log=self.logs.append, ip="/bin/true",
                                    sysfs=self.kernel.root)
        self.helper.usb = usb.UsbLending(self.helper, usb.UsbSysfs(self.kernel.root,
                                                                   write=self.kernel.write),
                                         clock=self.clock, watch_s=0.05, wait_s=1.0)
        self.client = hc.HelperClient(self.path, timeout=10)

    def __enter__(self) -> Running:
        self.helper.bind()
        self.thread = threading.Thread(target=self.helper.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.helper.stop()
        self.thread.join(5)
        for s in self.kernel.sockets.values():
            s.close()

    def lending(self) -> usb.UsbLending:
        lent: usb.UsbLending = self.helper.usb
        return lent


class Conn:
    """A TCP connection on 127.0.0.1: the client's end and ours (what the helper gets)."""

    def __init__(self, source: str = "127.0.0.1") -> None:
        srv = socket.create_server(("127.0.0.1", 0))
        self.client = socket.socket()
        self.client.bind((source, 0))
        self.client.connect(srv.getsockname())
        self.ours, _ = srv.accept()
        self.ours.settimeout(5)   # (non-blocking inside, as an asyncio or timed socket is)
        srv.close()

    def close(self) -> None:
        self.client.close()
        self.ours.close()


def export(r: Running, conn: Conn, **over):
    args = dict(busid="1-2", vid="0bfd", pid="0117", serial="012345", peer="127.0.0.1",
                seconds=600, lease="L1", bus="bus1", user="api-token:ops",
                name="1-2.abcdefghijkm")
    args.update(over)
    return r.client.usb_export(conn.ours, **args)


def open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def wait_for(cond, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


GIVE_BACK = [("bus/usb/drivers/usbip-host/unbind", "1-2"),
             ("bus/usb/drivers/usbip-host/match_busid", "del 1-2"),
             ("bus/usb/drivers/usbip-host/rebind", "1-2")]


def back_to_its_driver(k: FakeKernel, busid: str = "1-2") -> bool:
    intf = os.path.join(k.dev(busid), f"{busid}:1.0")
    return (k.driver(busid) == "usb" and os.path.isdir(os.path.join(intf, "net", "can0"))
            and os.path.basename(os.readlink(os.path.join(intf, "driver"))) == "kvaser_usb"
            and busid not in k.table and k.status(busid) is None)


# --------------------------------------------------------------------------------------
def test_allow_list():
    path = write_allow({"usb": ["0BFD:0117", "0bfd:0118:AB:12", "0bfd", "0bfd:117", 5,
                                "0bfd:0117:", "046d:c077:x\ny"], "can": []})
    allow = daemon.load_allow_list(path, UID)
    assert allow.usb == [("0bfd", "0117", ""), ("0bfd", "0118", "AB:12")], allow.usb
    assert "usb[2] is left out" in allow.problem and "usb[6] is left out" in allow.problem, \
        allow.problem
    assert usb.allowed(allow.usb, "0bfd", "0117", "anything")
    assert usb.allowed(allow.usb, "0bfd", "0118", "AB:12")
    assert not usb.allowed(allow.usb, "0bfd", "0118", "AB:13")
    assert not daemon.load_allow_list(write_allow({"usb": "0bfd:0117"}), UID).usb
    print("allow-list: usb entries VID:PID and VID:PID:serial (hex, any case); others left "
          "out with a note  OK")


def test_status():
    with Running() as r:
        k = r.kernel
        k.plug("1-2", LEAF)
        k.plug("1-3", MOUSE, intf_driver="usbhid", net="")
        got = r.client.usb_status()
        assert got["usbip_host"] is True and got["ended"] == [] and \
            got["allow_problem"] == "", got
        (d,) = got["devices"]
        assert (d["busid"], d["vid"], d["pid"], d["serial"], d["driver"], d["status"]) == (
            "1-2", "0bfd", "0117", "012345", "usb", None), d
        assert d["product"] == "Kvaser Leaf v3" and d["export"] is None
        assert d["interfaces"] == [{"name": "1-2:1.0", "driver": "kvaser_usb",
                                    "net": ["can0"]}], d["interfaces"]
        rec = d["record"]
        assert rec == {"path": "/sys/devices/pci0000:00/0000:00:14.0/usb1/1-2", "busid": "1-2",
                       "busnum": 1, "devnum": 5, "speed": 3, "idVendor": 0x0bfd,
                       "idProduct": 0x0117, "bcdDevice": 0x0100, "bDeviceClass": 0,
                       "bDeviceSubClass": 0, "bDeviceProtocol": 0, "bConfigurationValue": 1,
                       "bNumConfigurations": 1, "bNumInterfaces": 1,
                       "interfaces": [[255, 255, 255]]}, rec
        sysfs = r.lending().sysfs
        assert sysfs.record("1-3")["speed"] == 1   # "1.5": low speed, as usbipd reads it
        for text, num in (("12", 2), ("480", 3), ("5000", 5), ("10000", 0), ("x", 0)):
            assert usb.SPEEDS.get(text, 0) == num
        assert not k.writes, "status writes nothing"
    with Running(usbip_host=False) as r:
        assert r.client.usb_status()["usbip_host"] is False
    with Running({"usb": ["0bfd"]}) as r:   # what is wrong with the allow-list is told
        r.kernel.plug("1-2", LEAF)
        got = r.client.usb_status()
        assert got["devices"] == [] and "usb[0] is left out" in got["allow_problem"], got
    print("usb.status: only allow-listed devices; identity, driver, interfaces with their "
          "CAN interface, the device record as usbipd reads it  OK")


def test_export_and_give_back():
    with Running() as r:
        k = r.kernel
        k.plug("1-2", LEAF)
        conn = Conn()
        before = open_fds()
        try:
            reply = export(r, conn)
            fd = conn.ours.fileno()
            assert k.writes == [("bus/usb/drivers/usb/unbind", "1-2"),
                                ("bus/usb/drivers/usbip-host/match_busid", "add 1-2"),
                                ("bus/usb/drivers/usbip-host/bind", "1-2"),
                                ("bus/usb/devices/1-2/usbip_sockfd", k.writes[3][1])], k.writes
            assert int(k.writes[3][1]) != fd, "the number is the helper's own descriptor"
            assert reply["status"] == 2 and reply["driver"] == "usb", reply
            assert reply["device"]["busid"] == "1-2" and reply["device"]["devnum"] == 5
            assert k.status("1-2") == 2 and k.driver("1-2") == "usbip-host"
            assert not os.path.exists(os.path.join(k.dev("1-2"), "1-2:1.0", "net")), \
                "the CAN interface is gone while it is lent"
            s = conn.ours
            assert s.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 15
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 5
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 4
            assert s.getsockopt(socket.IPPROTO_TCP, usb.TCP_USER_TIMEOUT) == 30000
            assert s.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) == 1
            assert not fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_NONBLOCK, "handed over blocking"
            # (the stand-in kernel's reference to the connection is a descriptor here)
            # (the helper closes its end of the request's connection right after replying)
            assert wait_for(lambda: open_fds() == before + 1), "the helper keeps no descriptor"
            # the kernel holds the connection: ours closed, the client still talks to it
            conn.ours.close()
            conn.client.sendall(b"urb")
            assert k.sockets["1-2"].recv(3) == b"urb"
            got = r.client.usb_status()["devices"][0]
            assert got["status"] == 2 and got["export"]["lease"] == "L1" and \
                got["export"]["peer"] == "127.0.0.1" and got["export"]["name"] == \
                "1-2.abcdefghijkm" and got["export"]["until"] == r.clock.t + 600, got
            # a second export of it: busy
            other = Conn()
            try:
                export(r, other)
                raise AssertionError("lent twice")
            except hc.HelperError as e:
                assert "lent out already" in str(e), e
            finally:
                other.close()
            # usb.renew moves the end; usb.release with another lease is refused
            assert r.client.usb_renew("1-2", "L1", 1200)["until"] == r.clock.t + 1200
            for bad in (("L2",), ):
                try:
                    r.client.usb_release("1-2", *bad)
                    raise AssertionError("released under another lease")
                except hc.HelperError as e:
                    assert "another lease" in str(e), e
            del k.writes[:]
            got = r.client.usb_release("1-2", "L1")
            assert got == {"id": got["id"], "ok": True, "released": True, "driver": "usb"}, got
            assert k.writes == [("bus/usb/devices/1-2/usbip_sockfd", "-1"), *GIVE_BACK], \
                k.writes
            assert back_to_its_driver(k), "its own driver and can0 are back"
            ended = r.client.usb_status()["ended"]
            assert [(e["busid"], e["lease"], e["reason"]) for e in ended] == [
                ("1-2", "L1", "given back by ser2netweb")], ended
            # nothing lent: usb.release changes nothing
            del k.writes[:]
            assert r.client.usb_release("1-2")["released"] is False and not k.writes
            # lent again; the client goes away while usb.release writes -1: no error said
            conn2 = Conn()
            try:
                export(r, conn2, lease="L3")
            finally:
                conn2.close()
            k.detach_first["1-2"] = True
            del r.logs[:]
            assert r.client.usb_release("1-2", "L3")["released"] is True
            assert not any("usbip_sockfd" in ln for ln in r.logs), r.logs
            assert back_to_its_driver(k)
        finally:
            conn.close()
    print("usb.export: usbip bind's writes without newlines, then the socket number to "
          "usbip_sockfd; keepalive 15/5/4, user timeout 30 s, nodelay, blocking; no "
          "descriptor kept; usb.release: -1, unbind, match_busid del, rebind -> its own "
          "driver and can0 back; renew; another lease refused  OK")


def test_refusals():
    with Running({"usb": ["0bfd:0117:012345"]}) as r:
        k = r.kernel
        k.plug("1-2", LEAF)
        k.plug("1-3", MOUSE, intf_driver="usbhid", net="")
        k.plug("1-4", HUB, intf_driver="hub", net="")
        cases = [
            (dict(busid="1-3", vid="046d", pid="c077", serial=""), "not on the helper's "
                                                                   "allow-list"),
            (dict(serial="999"), "is 0bfd:0117:012345, not 0bfd:0117:999"),
            (dict(peer="10.0.0.9"), "comes from 127.0.0.1, not from 10.0.0.9"),
            (dict(busid="1-9"), "There is no USB device 1-9"),
            (dict(busid="../1-2"), "busid must be a USB bus id"),
            (dict(vid="0bfdx"), "vid must be four hex digits"),
            (dict(seconds=0), "seconds must be 1 to"),
            (dict(user="a\nb"), "user must be text"),
        ]
        for over, want in cases:
            conn = Conn()
            try:
                export(r, conn, **over)
                raise AssertionError(f"exported with {over}")
            except hc.HelperError as e:
                assert want in str(e), (over, e)
            finally:
                conn.close()
        assert not k.writes, k.writes
        # a hub (allow-listed by its ids, still refused)
        r.helper.allow_file = write_allow({"usb": ["05e3:0610"]})
        conn = Conn()
        try:
            export(r, conn, busid="1-4", vid="05e3", pid="0610", serial="")
            raise AssertionError("a hub exported")
        except hc.HelperError as e:
            assert "is a hub" in str(e), e
        finally:
            conn.close()
        r.helper.allow_file = write_allow({"usb": ["0bfd:0117"]})
        # no socket, a socket that is not TCP
        try:
            r.client.call("usb.export", busid="1-2", vid="0bfd", pid="0117", serial="012345",
                          peer="127.0.0.1", seconds=60)
            raise AssertionError("exported without a socket")
        except hc.HelperError as e:
            assert "passed along" in str(e), e
        a, b = socket.socketpair()
        try:
            r.client.call("usb.export", fds=(a.fileno(),), busid="1-2", vid="0bfd", pid="0117",
                          serial="012345", peer="127.0.0.1", seconds=60)
            raise AssertionError("a Unix socket exported")
        except hc.HelperNotPermitted as e:
            assert "Only a TCP connection" in str(e), e
        finally:
            a.close()
            b.close()
        assert not k.writes
        # usbip-host's bind fails: the device goes back to its own driver
        k.fail_bind = True
        conn = Conn()
        try:
            export(r, conn)
            raise AssertionError("exported though usbip-host did not take it")
        except hc.HelperError as e:
            assert "usbip-host did not take it" in str(e), e
        finally:
            conn.close()
        k.fail_bind = False
        # (back on its driver through drivers_probe; del leaves the "added" entry, no rebind)
        assert k.driver("1-2") == "usb" and k.writes[-2:] == [
            ("bus/usb/drivers/usbip-host/match_busid", "del 1-2"),
            ("bus/usb/drivers_probe", "1-2")], (k.driver("1-2"), k.writes)
        assert not r.lending().exports
    with Running(usbip_host=False) as r:
        r.kernel.plug("1-2", LEAF)
        conn = Conn()
        try:
            export(r, conn)
            raise AssertionError("exported without usbip-host")
        except hc.HelperNotSupported as e:
            assert "modprobe usbip-host" in str(e), e
        finally:
            conn.close()
        assert r.kernel.driver("1-2") == "usb", "left where it was"
    print("usb.export refused: not allow-listed, another identity, another address, no such "
          "device, bad arguments, a hub, no socket, not TCP, no usbip-host; a failed bind "
          "goes back to its driver  OK")


def test_watcher():
    with Running() as r:
        k, lent = r.kernel, r.lending()
        k.plug("1-2", LEAF)
        lent.start()

        def lend(**over) -> Conn:
            conn = Conn()
            export(r, conn, **over)
            del k.writes[:]
            return conn

        def ended() -> list[str]:
            return [e["reason"] for e in r.client.usb_status()["ended"]]

        # the client goes away: usbip_status back to 1 -> given back
        conn = lend()
        k.peer_gone("1-2")
        assert wait_for(lambda: len(lent.ended) == 1), "given back"
        assert k.writes == GIVE_BACK, k.writes
        assert back_to_its_driver(k) and ended() == ["client gone"]
        conn.close()
        # a stub error (3)
        conn = lend(lease="L2")
        k.peer_gone("1-2", error=True)
        assert wait_for(lambda: len(lent.ended) == 2)
        assert back_to_its_driver(k) and ended()[-1] == "stub error"
        conn.close()
        # the time is over: -1 first (it is in use)
        conn = lend(lease="L3", seconds=30)
        r.clock.t += 31
        assert wait_for(lambda: len(lent.ended) == 3)
        assert k.writes == [("bus/usb/devices/1-2/usbip_sockfd", "-1"), *GIVE_BACK], k.writes
        assert back_to_its_driver(k) and ended()[-1] == "time over"
        conn.close()
        # unplugged while lent: given back (match_busid del is tried, no rebind)
        conn = lend(lease="L4")
        k.unplug("1-2")
        assert wait_for(lambda: len(lent.ended) == 4)
        assert k.writes == [("bus/usb/drivers/usbip-host/match_busid", "del 1-2")], k.writes
        assert ended()[-1] == "unplugged", ended()
        # plugged in again at that bus id: the generic driver is probed first, so its own
        # driver has it (usbip-host keeps the entry: del leaves an "added" one)
        k.plug("1-2", LEAF, driver="")
        k.write(k.p("bus/usb/drivers_probe"), "1-2")    # (the kernel probes a new device)
        assert k.driver("1-2") == "usb" and k.table == {"1-2": "added"}, k.table
        del k.writes[:]
        # and it can be lent again: add is a no-op for a known entry, bind takes it
        conn.close()
        conn = lend(lease="L5")
        assert k.status("1-2") == 2
        k.peer_gone("1-2")
        assert wait_for(lambda: len(lent.ended) == 5 and back_to_its_driver(k)), k.table
        conn.close()
        # someone bound an allow-listed adapter to usbip-host by hand: given back
        del k.writes[:]
        k.write(k.p("bus/usb/drivers/usb/unbind"), "1-2")
        k.write(k.p("bus/usb/drivers/usbip-host/match_busid"), "add 1-2")
        k.write(k.p("bus/usb/drivers/usbip-host/bind"), "1-2")
        assert wait_for(lambda: len(lent.ended) == 6), k.driver("1-2")
        assert back_to_its_driver(k) and ended()[-1] == "bound to usbip-host with no lending"
        # ser2netweb gives it back while the watcher looks: its first step (-1) makes the
        # status read "client gone", but once the watcher may act the export is gone: it
        # is given back once, and ended once
        conn = lend(lease="L6")
        lock, waiting, done = r.helper.lock, threading.Event(), threading.Event()

        class Watched:
            """The helper's lock, telling when the watcher waits for it and lets go."""

            def __enter__(self) -> None:
                waiting.set()
                lock.acquire()

            def __exit__(self, *exc) -> None:
                lock.release()
                done.set()

        try:
            with lock:
                r.helper.lock = Watched()
                k.write(k.p("bus/usb/devices/1-2/usbip_sockfd"), "-1")
                assert waiting.wait(5), "the watcher acts on the status it read"
                lent.give_back("1-2", lent.exports.pop("1-2").driver)   # (as usb.release)
            assert done.wait(5)
        finally:
            r.helper.lock = lock
        assert k.writes == [("bus/usb/devices/1-2/usbip_sockfd", "-1"), *GIVE_BACK], k.writes
        assert back_to_its_driver(k) and len(lent.ended) == 6, list(lent.ended)[6:]
        conn.close()
        # usb.release pops the export before it gives the device back: a watcher looking
        # in between sees it bound to usbip-host with no lending. Once it may act, the
        # device is back with its driver: no stray to give back, nothing written or ended
        conn = lend(lease="L7")
        waiting.clear()
        done.clear()
        try:
            with lock:
                r.helper.lock = Watched()
                exp = lent.exports.pop("1-2")                   # (as usb.release: first
                assert waiting.wait(5), "the watcher takes it for a stray"
                lent.give_back("1-2", exp.driver)               # the export, then the device)
            assert done.wait(5)
        finally:
            r.helper.lock = lock
        assert k.writes == [("bus/usb/devices/1-2/usbip_sockfd", "-1"), *GIVE_BACK], k.writes
        assert back_to_its_driver(k) and len(lent.ended) == 6, list(lent.ended)[6:]
        conn.close()
        lent.stop()
    print("watcher: gives back when the client goes away (1), on a stub error (3), at the "
          "end of the time (-1 first), on unplugging (no rebind; plugged in again it is its "
          "driver's and can be lent again), and an allow-listed device bound by hand; not "
          "once more, nor as a stray, what ser2netweb gave back while it looked  OK")


def test_recovery():
    with Running() as r:
        k, lent = r.kernel, r.lending()
        k.plug("1-2", LEAF)
        k.plug("1-3", MOUSE, intf_driver="usbhid", net="")
        k.plug("1-5", dict(LEAF, serial="067890", devnum="11"), net="can1")
        # an earlier helper left 1-2 lent (in use), the mouse bound by someone's usbipd,
        # and a stale match_busid entry for 1-5 (its export never bound)
        for busid in ("1-2", "1-3"):
            k.write(k.p(f"bus/usb/drivers/{k.driver(busid)}/unbind"), busid)
            k.write(k.p("bus/usb/drivers/usbip-host/match_busid"), f"add {busid}")
            k.write(k.p("bus/usb/drivers/usbip-host/bind"), busid)
        a, b = socket.socketpair()
        k.write(k.p("bus/usb/devices/1-2/usbip_sockfd"), str(a.fileno()))
        k.write(k.p("bus/usb/drivers/usbip-host/match_busid"), "add 1-5")
        k.write(k.p("bus/usb/drivers/usbip-host/match_busid"), "add 3-1")   # not plugged in
        del k.writes[:]
        usb.start(r.helper)
        try:
            assert back_to_its_driver(k, "1-2"), "lent by the earlier run: back"
            assert k.driver("1-3") == "usbip-host", "not on the allow-list: left alone"
            assert k.driver("1-5") == "usb" and k.table.get("1-5") == "added", \
                "a stale entry of a device usbip-host never took: no rebind, left"
            assert all(w[0] != "bus/usb/drivers/usbip-host/rebind" or w[1] == "1-2"
                       for w in k.writes), k.writes
            assert any("match_busid still names 1-5, 3-1" in ln for ln in r.logs), r.logs
            assert any("left by an earlier run" in ln for ln in r.logs), r.logs
        finally:
            lent.stop()
            a.close()
            b.close()
    print("start-up: an allow-listed device left lent goes back, another kind is left "
          "alone; stale match_busid entries are named in the log, never rebound  OK")


if __name__ == "__main__":
    try:
        test_allow_list()
        test_status()
        test_export_and_give_back()
        test_refusals()
        test_watcher()
        test_recovery()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("\nPASS: helper USB/IP ops")
