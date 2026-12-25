"""Lending a USB adapter over USB/IP (the helper's usb.* ops; ser2netweb/helper/__init__.py
says how they are asked). ser2netweb itself speaks the USB/IP handshake with the client
(ser2netweb/can/usbip.py) and checks the lease; this module does the part that needs root,
the way the kernel's own usbipd and `usbip bind` / `usbip unbind` do it
(tools/usb/usbip/src in the kernel tree):

  export   the device's driver lets go of it (drivers/<driver>/unbind), usbip-host is told
           to take it (drivers/usbip-host/match_busid "add <busid>", then .../bind), the
           connected socket ser2netweb passed along gets SO_KEEPALIVE, TCP_USER_TIMEOUT and
           TCP_NODELAY, and its number goes to the device's usbip_sockfd: from then on the
           kernel's stub carries the USB traffic on that connection (usbip_status 2).
  release  usbip_sockfd -1 when it is in use (the stub shuts the connection down and
           resets the device), drivers/usbip-host/unbind, match_busid "del <busid>",
           drivers/usbip-host/rebind (the device is probed again: its own driver takes it,
           the CAN interface comes back), and a wait until a driver has it.

Every write is the bare value, without a trailing newline (match_busid takes the rest of
what is written as the bus id), and the ops run one at a time (Helper.lock).

The helper owns the end of a lending: a watcher thread releases a device when the time
ser2netweb gave it is over, when usbip_status says the client went away (back to 1) or the
stub failed (3), when the device was unplugged (match_busid "del" is tried: the kernel may
keep the entry of a device it had bound), and when an adapter of the allow-list is found
bound to usbip-host with nobody it was exported to (left by a helper that crashed, or bound
by hand). At the start the helper does the same for what an earlier run left.

Only devices the allow-list's "usb" entries name are touched: "VID:PID" (any serial) or
"VID:PID:serial", in hex as lsusb shows them (packaging/can/helper.json).
"""
from __future__ import annotations

import sys

if not sys.platform.startswith("linux"):
    raise ImportError("the ser2netweb helper is a Linux service")

import collections
import dataclasses
import errno
import ipaddress
import os
import re
import socket
import threading
import time
from collections.abc import Callable
from typing import Any, Optional

from .daemon import HEX4, Helper, Refusal, Request, load_allow_list, op

# a USB device's bus id in sysfs (bus-port[.port...]); never a root hub (usb1) or an
# interface (1-2:1.0)
BUSID = re.compile(r"[1-9][0-9]{0,2}-[0-9]{1,3}(?:\.[0-9]{1,3}){0,6}")
USBIP_HOST = "usbip-host"
AVAILABLE, USED, ERROR = 1, 2, 3          # usbip_status (SDEV_ST_* of usbip_common.h)
# the speed attribute as usbipd reads it (read_attr_speed: anything else is unknown, 0)
SPEEDS = {"1.5": 1, "12": 2, "480": 3, "53.3-480": 4, "5000": 5}
EXPORT_MAX_S = 24 * 3600     # the longest time one export may be given
TEXT_MAX = 200               # lease, bus, user, name: what ser2netweb notes with an export
WATCH_S = 1.0                # how often the watcher looks
RETRY_S = (10.0, 600.0)      # a device that can't be given back: tried again after (growing to)
WAIT_S = 5.0                 # the longest wait for the kernel (status, a driver)
KEEPALIVE = {"TCP_KEEPIDLE": 15, "TCP_KEEPINTVL": 5, "TCP_KEEPCNT": 4}
USER_TIMEOUT_MS = 30_000     # unacknowledged data (and keepalive probes) give up after this
TCP_USER_TIMEOUT = getattr(socket, "TCP_USER_TIMEOUT", 18)
ENDED_KEPT = 32              # how many ended exports usb.status reports


def write_attr(path: str, text: str) -> None:
    """Write a sysfs attribute: exactly `text`, in one write (no newline added)."""
    data = text.encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if os.write(fd, data) != len(data):
            raise OSError(errno.EIO, f"short write to {path}")
    finally:
        os.close(fd)


def canonical_ip(text: str) -> str:
    """An address as one compares them: canonical, IPv4-mapped IPv6 as IPv4 ("" if none)."""
    try:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return ""
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def allowed(entries: list[tuple[str, str, str]], vid: str, pid: str, serial: str) -> bool:
    return any(v == vid and p == pid and (not s or s == serial) for v, p, s in entries)


# --------------------------------------------------------------------------------------
# sysfs
# --------------------------------------------------------------------------------------
class UsbSysfs:
    """The USB part of sysfs under `root` (tests give a tree of their own and a `write` that
    plays the kernel)."""

    def __init__(self, root: str = "/sys", write: Optional[Callable[[str, str], None]] = None):
        self.root = root
        self.write = write or write_attr

    # --- where things are -------------------------------------------------------------
    @property
    def devices(self) -> str:
        return os.path.join(self.root, "bus", "usb", "devices")

    def drivers(self, *parts: str) -> str:
        return os.path.join(self.root, "bus", "usb", "drivers", *parts)

    @property
    def drivers_probe(self) -> str:
        return os.path.join(self.root, "bus", "usb", "drivers_probe")

    def device(self, busid: str, *parts: str) -> str:
        return os.path.join(self.devices, busid, *parts)

    # --- reading ----------------------------------------------------------------------
    def read(self, path: str) -> Optional[str]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read(4096).strip()
        except OSError:
            return None

    def attr(self, busid: str, name: str) -> Optional[str]:
        return self.read(self.device(busid, name))

    def present(self, busid: str) -> bool:
        return os.path.isfile(self.device(busid, "idVendor"))

    def busids(self) -> list[str]:
        try:
            names = os.listdir(self.devices)
        except OSError:
            return []
        return sorted(n for n in names if BUSID.fullmatch(n) and self.present(n))

    def driver(self, busid: str) -> str:
        """The name of the device's driver ("" for none)."""
        link = self.device(busid, "driver")
        try:
            return os.path.basename(os.readlink(link))
        except OSError:
            return ""

    def identity(self, busid: str) -> Optional[tuple[str, str, str]]:
        vid, pid = self.attr(busid, "idVendor"), self.attr(busid, "idProduct")
        if vid is None or pid is None:
            return None
        return vid.lower(), pid.lower(), self.attr(busid, "serial") or ""

    def status(self, busid: str) -> Optional[int]:
        """usbip_status (1 available, 2 used, 3 error); None when usbip-host doesn't have it."""
        text = self.attr(busid, "usbip_status")
        try:
            return int(text) if text is not None else None
        except ValueError:
            return None

    def usbip_host(self) -> bool:
        return os.path.isfile(self.drivers(USBIP_HOST, "match_busid"))

    def bound_to_usbip_host(self) -> list[str]:
        try:
            names = os.listdir(self.drivers(USBIP_HOST))
        except OSError:
            return []
        return sorted(n for n in names if BUSID.fullmatch(n))

    def match_busids(self) -> list[str]:
        text = self.read(self.drivers(USBIP_HOST, "match_busid"))
        return [n for n in (text or "").split() if BUSID.fullmatch(n)]

    def syspath(self, busid: str) -> str:
        """The device's path as udev gives it (/sys/devices/...): usbipd's `path`."""
        real = os.path.realpath(self.device(busid))
        rel = os.path.relpath(real, os.path.realpath(self.root))
        return "/sys/" + rel if not rel.startswith("..") else real

    def _number(self, busid: str, name: str, base: int, default: int = 0) -> int:
        text = self.attr(busid, name)
        try:
            return int(text, base) if text else default
        except ValueError:
            return default

    def record(self, busid: str) -> dict[str, Any]:
        """What usbipd reads of a device (read_usb_device, read_usb_interface): the fields of
        the 312-byte device record of the USB/IP protocol, and its interfaces."""
        cfg = self._number(busid, "bConfigurationValue", 10)
        count = self._number(busid, "bNumInterfaces", 10)
        busnum = self._number(busid, "busnum", 10, int(busid.split("-", 1)[0]))
        interfaces = []
        for i in range(count):  # (the interface's folder is in the device's: 1-2/1-2:1.0)
            d = f"{busid}/{busid}:{cfg}.{i}"
            interfaces.append([self._number(d, n, 16) for n in (
                "bInterfaceClass", "bInterfaceSubClass", "bInterfaceProtocol")])
        return {
            "path": self.syspath(busid), "busid": busid, "busnum": busnum,
            "devnum": self._number(busid, "devnum", 10),
            "speed": SPEEDS.get(self.attr(busid, "speed") or "", 0),
            "idVendor": self._number(busid, "idVendor", 16),
            "idProduct": self._number(busid, "idProduct", 16),
            "bcdDevice": self._number(busid, "bcdDevice", 16),
            "bDeviceClass": self._number(busid, "bDeviceClass", 16),
            "bDeviceSubClass": self._number(busid, "bDeviceSubClass", 16),
            "bDeviceProtocol": self._number(busid, "bDeviceProtocol", 16),
            "bConfigurationValue": cfg,
            "bNumConfigurations": self._number(busid, "bNumConfigurations", 10),
            "bNumInterfaces": count, "interfaces": interfaces}

    def interfaces(self, busid: str) -> list[dict[str, Any]]:
        """The device's interfaces: name, driver, and the network interfaces they made."""
        out = []
        prefix = busid + ":"
        try:
            names = sorted(os.listdir(self.device(busid)))
        except OSError:
            return []
        for name in names:
            if not name.startswith(prefix):
                continue
            path = self.device(busid, name)
            try:
                driver = os.path.basename(os.readlink(os.path.join(path, "driver")))
            except OSError:
                driver = ""
            try:
                net = sorted(os.listdir(os.path.join(path, "net")))
            except OSError:
                net = []
            out.append({"name": name, "driver": driver, "net": net})
        return out

    def describe(self, busid: str) -> dict[str, Any]:
        ident = self.identity(busid) or ("", "", "")
        return {"busid": busid, "vid": ident[0], "pid": ident[1], "serial": ident[2],
                "manufacturer": self.attr(busid, "manufacturer") or "",
                "product": self.attr(busid, "product") or "",
                "driver": self.driver(busid), "status": self.status(busid),
                "interfaces": self.interfaces(busid), "record": self.record(busid)}

    def on_vhci(self, busid: str) -> bool:
        return "vhci_hcd" in os.path.realpath(self.device(busid))


# --------------------------------------------------------------------------------------
# lending
# --------------------------------------------------------------------------------------
@dataclasses.dataclass
class Export:
    busid: str
    vid: str
    pid: str
    serial: str
    driver: str          # the driver it had: the one it goes back to
    peer: str
    until: float
    since: float
    lease: str = ""      # what ser2netweb noted with it (its lease, bus, user, the bus id
    bus: str = ""        # string the client asked for): given back by usb.status, so a
    user: str = ""       # restarted ser2netweb knows what is lent
    name: str = ""

    def view(self) -> dict[str, Any]:
        return {"lease": self.lease, "bus": self.bus, "user": self.user, "name": self.name,
                "peer": self.peer, "until": self.until, "since": self.since,
                "driver": self.driver}


class UsbLending:
    """The devices this helper lent out, and the watcher that takes them back."""

    def __init__(self, helper: Helper, sysfs: Optional[UsbSysfs] = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, watch_s: float = WATCH_S,
                 wait_s: float = WAIT_S) -> None:
        self.helper = helper
        self.sysfs = sysfs or UsbSysfs(helper.sysfs)
        self.clock = clock
        self.sleep = sleep
        self.watch_s = watch_s
        self.wait_s = wait_s
        self.exports: dict[str, Export] = {}
        self.ended: collections.deque[dict[str, Any]] = collections.deque(maxlen=ENDED_KEPT)
        # busid -> (when to try again, the pause then): bound to usbip-host with no lending,
        # and could not be given back
        self.stuck: dict[str, tuple[float, float]] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # --- the allow-list ---------------------------------------------------------------
    def entries(self, quiet: bool = False) -> list[tuple[str, str, str]]:
        allow = (load_allow_list(self.helper.allow_file, self.helper.owner) if quiet
                 else self.helper.allow_list())
        return allow.usb

    def _allowed(self, busid: str, entries: list[tuple[str, str, str]]) -> bool:
        ident = self.sysfs.identity(busid)
        return ident is not None and allowed(entries, *ident)

    # --- waiting for the kernel ---------------------------------------------------------
    def _wait(self, done: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + self.wait_s
        while not done():
            if time.monotonic() >= deadline:
                return False
            self.sleep(0.02)
        return True

    def _write(self, path: str, text: str, what: str) -> None:
        try:
            self.sysfs.write(path, text)
        except OSError as e:
            raise Refusal("failed", f"{what}: {e.strerror or e}.") from None

    # --- export -------------------------------------------------------------------------
    def bind(self, busid: str, driver: str) -> None:
        """Hand the device to usbip-host (usbip bind): its driver lets go, match_busid add,
        bind. On a failure it goes back to its driver."""
        s = self.sysfs
        if not s.usbip_host():
            raise Refusal("not_supported", "The kernel module usbip-host is not loaded (sudo "
                                           "modprobe usbip-host; at boot: a line usbip-host "
                                           "in /etc/modules-load.d/usbip-host.conf).")
        if driver:
            self._write(s.drivers(driver, "unbind"), busid, f"{busid}: {driver} did not let "
                                                            "go of it")
        try:
            self._write(s.drivers(USBIP_HOST, "match_busid"), f"add {busid}",
                        f"{busid}: usbip-host match_busid add")
            self._write(s.drivers(USBIP_HOST, "bind"), busid, f"{busid}: usbip-host did not "
                                                              "take it")
            if not self._wait(lambda: s.status(busid) == AVAILABLE):
                raise Refusal("failed", f"{busid}: usbip-host took it but its usbip_status is "
                                        f"{s.status(busid)}, not 1 (available).")
        except Refusal:
            self.give_back(busid, driver)
            raise

    def export(self, req: Request) -> dict[str, Any]:
        a = req.args
        busid = _busid(a.get("busid"))
        vid, pid = _hex4(a.get("vid"), "vid"), _hex4(a.get("pid"), "pid")
        serial = _text(a.get("serial"), "serial", 255)
        peer = canonical_ip(_text(a.get("peer"), "peer", 64))
        seconds = _seconds(a.get("seconds"))
        notes = {k: _text(a.get(k), k, TEXT_MAX) for k in ("lease", "bus", "user", "name")}
        if not peer:
            raise Refusal("invalid", "peer must be the client's IP address.")
        if not req.fds:
            raise Refusal("invalid", "usb.export needs the client's connection passed along "
                                     "(SCM_RIGHTS).")
        fd = req.fds.pop(0)
        try:
            sock = socket.socket(fileno=fd)
        except OSError:
            os.close(fd)
            raise Refusal("invalid", "usb.export needs a socket passed along.") from None
        req.what = f"{busid} ({vid}:{pid}) to {peer} for {seconds} s"
        try:
            if sock.family not in (socket.AF_INET, socket.AF_INET6) or \
                    sock.type != socket.SOCK_STREAM:
                raise Refusal("not_permitted", "Only a TCP connection is handed to usbip-host.")
            try:
                got = canonical_ip(sock.getpeername()[0])
            except OSError:
                raise Refusal("invalid", "The connection passed along is not connected.") \
                    from None
            if got != peer:
                raise Refusal("not_permitted", f"The connection comes from {got}, not from "
                                               f"{peer}.")
            with self.helper.lock:
                driver = self._check(busid, vid, pid, serial)
                self.bind(busid, driver)
                try:
                    self._tune(sock)
                    sock.setblocking(True)
                    self._write(self.sysfs.device(busid, "usbip_sockfd"), str(sock.fileno()),
                                f"{busid}: usbip_sockfd")
                    if not self._wait(lambda: self.sysfs.status(busid) != AVAILABLE) or \
                            self.sysfs.status(busid) != USED:
                        raise Refusal("failed", f"{busid}: usbip-host did not take the "
                                                f"connection (usbip_status "
                                                f"{self.sysfs.status(busid)}).")
                    record = self.sysfs.record(busid)
                except Exception:
                    self.give_back(busid, driver)
                    raise
                now = self.clock()
                self.exports[busid] = Export(busid, vid, pid, serial, driver, peer,
                                             now + seconds, now, **notes)
        finally:
            sock.close()  # (the helper's copy: the kernel holds its own)
        self.start()
        return {"status": USED, "driver": driver, "device": record}

    def _check(self, busid: str, vid: str, pid: str, serial: str) -> str:
        """The device's driver, once it is known to be the device asked for, on the
        allow-list and free."""
        s = self.sysfs
        if not s.present(busid):
            raise Refusal("not_found", f"There is no USB device {busid}.")
        if s.identity(busid) != (vid, pid, serial):
            have = ":".join(s.identity(busid) or ())
            raise Refusal("not_permitted", f"{busid} is {have}, not {vid}:{pid}:{serial}.")
        if not allowed(self.entries(), vid, pid, serial):
            raise Refusal("not_permitted", f"{vid}:{pid} (serial {serial or 'none'}) is not on "
                                           f"the helper's allow-list ({self.helper.allow_file}"
                                           ", \"usb\").")
        if (s.attr(busid, "bDeviceClass") or "").lower() == "09":
            raise Refusal("not_permitted", f"{busid} is a hub.")
        if s.on_vhci(busid):
            raise Refusal("not_permitted", f"{busid} is itself attached over USB/IP.")
        if busid in self.exports:
            raise Refusal("busy", f"{busid} is lent out already.")
        driver = s.driver(busid)
        if driver == USBIP_HOST:
            raise Refusal("busy", f"{busid} is bound to usbip-host by something else.")
        return driver

    @staticmethod
    def _tune(sock: socket.socket) -> None:
        """What the connection needs before the kernel takes it: a dead peer is noticed
        (keepalive, user timeout), URBs go out at once (usbipd sets TCP_NODELAY too)."""
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in KEEPALIVE.items():
            opt = getattr(socket, name, None)
            if opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
        sock.setsockopt(socket.IPPROTO_TCP, TCP_USER_TIMEOUT, USER_TIMEOUT_MS)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    # --- release ------------------------------------------------------------------------
    def give_back(self, busid: str, driver: str = "") -> str:
        """The device back to its own driver (usbip unbind); the driver it has now. Errors
        on the way are logged, not raised: the steps after them still run.

        rebind is written only for a device usbip-host had bound until now (its entry
        then points at the present device): for one it never took, or one unplugged, the
        kernel's rebind would follow a pointer that is not set or no longer valid. Such a
        device is probed again through drivers_probe; the generic USB driver comes first
        there, so usbip-host never takes a device that way."""
        s = self.sysfs

        def step(path: str, text: str, what: str, quiet: tuple[int, ...] = ()) -> None:
            try:
                s.write(path, text)
            except OSError as e:
                if e.errno not in quiet:
                    self.helper.log(f"usb: {busid}: {what}: {e.strerror or e}")

        if not s.present(busid):
            if busid in s.match_busids():
                step(s.drivers(USBIP_HOST, "match_busid"), f"del {busid}", "match_busid del")
            return ""
        if s.status(busid) == USED:
            try:
                s.write(s.device(busid, "usbip_sockfd"), "-1")
            except OSError as e:
                # (the client went away meanwhile: the stub ended the connection itself and
                # takes no -1 any more; nothing went wrong)
                if not (e.errno == errno.EINVAL and s.status(busid) != USED):
                    self.helper.log(f"usb: {busid}: usbip_sockfd -1: {e.strerror or e}")
            if not self._wait(lambda: s.status(busid) != USED):
                self.helper.log(f"usb: {busid}: usbip_status still 2 after "
                                f"{self.wait_s:g} s; unbinding it anyway")
        stub = s.driver(busid) == USBIP_HOST
        if stub:
            step(s.drivers(USBIP_HOST, "unbind"), busid, "usbip-host unbind")
        if s.usbip_host():
            step(s.drivers(USBIP_HOST, "match_busid"), f"del {busid}", "match_busid del",
                 quiet=(errno.ENODEV,))
        rebound = False
        if stub and s.usbip_host():
            try:
                s.write(s.drivers(USBIP_HOST, "rebind"), busid)
                rebound = True
            except OSError as e:
                self.helper.log(f"usb: {busid}: usbip-host rebind: {e.strerror or e}")
        if not rebound and not s.driver(busid):
            step(s.drivers_probe, busid, "drivers_probe")
        if not self._wait(lambda: s.driver(busid) not in ("", USBIP_HOST)) and driver and \
                not s.driver(busid):
            step(s.drivers(driver, "bind"), busid, f"{driver} bind")
        return s.driver(busid)

    def release(self, busid: str, reason: str, stray: bool = False,
                seen: Optional[Export] = None) -> dict[str, Any]:
        """End an export (or, `stray`, give back a device bound to usbip-host that no export
        has: nothing happens when it was lent out in the meantime, or is no longer bound to
        usbip-host: a usb.release that ran while the watcher looked has popped its export
        before giving it back, so the watcher saw it bound with no export). `seen`: the
        export the watcher found ended; nothing happens when it is gone by now (given back
        in the meantime, while the watcher looked: its steps make the status look ended
        too)."""
        with self.helper.lock:
            if stray and (busid in self.exports or self.sysfs.driver(busid) != USBIP_HOST):
                return {"released": False, "driver": self.sysfs.driver(busid)}
            if seen is not None and self.exports.get(busid) is not seen:
                return {"released": False, "driver": self.sysfs.driver(busid)}
            exp = self.exports.pop(busid, None)
            driver = self.give_back(busid, exp.driver if exp is not None else "")
        if driver == USBIP_HOST:
            if exp is not None or busid not in self.stuck:   # (said once)
                self.helper.log(f"usb: {busid} could not be given back ({reason}): it is still "
                                "bound to usbip-host; tried again later")
            if exp is None:
                return {"released": False, "driver": driver}
        self.ended.append({**(exp.view() if exp is not None else {"lease": ""}),
                           "busid": busid, "reason": reason, "at": self.clock()})
        if driver != USBIP_HOST:
            now = f", driver {driver}" if driver else ""
            self.helper.log(f"usb: {busid} given back ({reason}){now}")
        return {"released": True, "driver": driver}

    # --- the watcher --------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._watch, name="helper-usb", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(5)

    def _watch(self) -> None:
        while not self._stop.wait(self.watch_s):
            try:
                self.check()
            except Exception as e:  # never ends the watch
                self.helper.log(f"usb: the watcher failed: {type(e).__name__}: {e}")

    def check(self) -> list[tuple[str, str]]:
        """One look: what was given back, and why."""
        s = self.sysfs
        now = self.clock()
        done: list[tuple[str, str]] = []
        for busid, exp in list(self.exports.items()):
            status = s.status(busid)
            reason = ("unplugged" if not s.present(busid) else
                      "stub error" if status == ERROR else
                      "client gone" if status == AVAILABLE else
                      "not bound to usbip-host any more" if status is None else
                      "time over" if now >= exp.until else "")
            if reason and self.release(busid, reason, seen=exp)["released"]:
                done.append((busid, reason))
        done += self.strays("bound to usbip-host with no lending")
        return done

    def strays(self, reason: str) -> list[tuple[str, str]]:
        """Give back the allow-listed devices bound to usbip-host that this helper did not
        lend out."""
        bound = [b for b in self.sysfs.bound_to_usbip_host() if b not in self.exports]
        for busid in [b for b in self.stuck if b not in bound]:
            del self.stuck[busid]
        now = time.monotonic()
        bound = [b for b in bound if b not in self.stuck or now >= self.stuck[b][0]]
        if not bound:
            return []
        entries = self.entries(quiet=True)
        done = []
        for busid in bound:
            if not self._allowed(busid, entries):
                continue
            got = self.release(busid, reason, stray=True)
            if got["released"]:
                done.append((busid, reason))
            elif got["driver"] == USBIP_HOST and busid not in self.exports:
                # (each try holds the lock every other op waits for, WAIT_S long)
                pause = (min(self.stuck[busid][1] * 2, RETRY_S[1]) if busid in self.stuck
                         else RETRY_S[0])
                self.stuck[busid] = (time.monotonic() + pause, pause)
        return done

    def recover(self) -> list[tuple[str, str]]:
        """At the start: what an earlier run left lent out goes back."""
        done = self.strays("left by an earlier run of the helper")
        s = self.sysfs
        stale = [b for b in s.match_busids() if s.driver(b) != USBIP_HOST]
        if stale:
            self.helper.log(f"usb: usbip-host's match_busid still names {', '.join(stale)} "
                            "(a device it had bound, or one whose bind failed): left as it "
                            "is; should usbip-host take an adapter of the allow-list, the "
                            "watcher gives it back")
        return done

    # --- what is there --------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        s = self.sysfs
        allow = load_allow_list(self.helper.allow_file, self.helper.owner)
        entries = allow.usb
        devices = []
        exports = dict(self.exports)  # (another connection or the watcher changes it meanwhile)
        for busid in s.busids():
            if busid in exports or self._allowed(busid, entries):
                d = s.describe(busid)
                exp = exports.get(busid)
                d["export"] = exp.view() if exp is not None else None
                devices.append(d)
        for busid, exp in exports.items():
            if not s.present(busid):
                devices.append({"busid": busid, "vid": exp.vid, "pid": exp.pid,
                                "serial": exp.serial, "present": False,
                                "export": exp.view()})
        return {"usbip_host": s.usbip_host(), "devices": devices, "ended": list(self.ended),
                "now": self.clock(), "allow_problem": allow.problem}

    def renew(self, busid: str, lease: str, seconds: int) -> dict[str, Any]:
        with self.helper.lock:
            exp = self.exports.get(busid)
            if exp is None:
                raise Refusal("not_found", f"{busid} is not lent out.")
            if lease and exp.lease != lease:
                raise Refusal("busy", f"{busid} is lent out under another lease.")
            exp.until = self.clock() + seconds
            return {"until": exp.until}


# --------------------------------------------------------------------------------------
# the ops
# --------------------------------------------------------------------------------------
def lending(h: Helper) -> UsbLending:
    """The helper's lending (made the first time an op needs it)."""
    if h.usb is None:
        h.usb = UsbLending(h)
    lent: UsbLending = h.usb
    return lent


def start(h: Helper) -> None:
    """At the start of the service: give back what an earlier run left, then watch."""
    lent = lending(h)
    for busid, reason in lent.recover():
        h.log(f"usb: {busid}: {reason}")
    lent.start()


def _busid(value: Any) -> str:
    if not isinstance(value, str) or not BUSID.fullmatch(value):
        raise Refusal("invalid", "busid must be a USB bus id (such as 1-2 or 3-1.4).")
    return value


def _hex4(value: Any, name: str) -> str:
    if not isinstance(value, str) or not HEX4.fullmatch(value.lower()):
        raise Refusal("invalid", f"{name} must be four hex digits.")
    return value.lower()


def _text(value: Any, name: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or \
            any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refusal("invalid", f"{name} must be text of at most {limit} characters.")
    return value


def _seconds(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= EXPORT_MAX_S:
        raise Refusal("invalid", f"seconds must be 1 to {EXPORT_MAX_S}.")
    return value


@op("usb.status")
def _status(h: Helper, req: Request) -> dict[str, Any]:
    return lending(h).status()


@op("usb.export")
def _export(h: Helper, req: Request) -> dict[str, Any]:
    return lending(h).export(req)


@op("usb.release")
def _release(h: Helper, req: Request) -> dict[str, Any]:
    lent = lending(h)
    busid = _busid(req.args.get("busid"))
    lease = _text(req.args.get("lease"), "lease", TEXT_MAX)
    req.what = busid
    exp = lent.exports.get(busid)
    if exp is None:
        if lent.sysfs.driver(busid) != USBIP_HOST:
            return {"released": False, "driver": lent.sysfs.driver(busid)}
        if not lent._allowed(busid, lent.entries()):
            raise Refusal("not_permitted", f"{busid} is not on the helper's allow-list "
                                           f"({h.allow_file}, \"usb\").")
    elif lease and exp.lease != lease:
        raise Refusal("busy", f"{busid} is lent out under another lease.")
    return lent.release(busid, "given back by ser2netweb")


@op("usb.renew")
def _renew(h: Helper, req: Request) -> dict[str, Any]:
    busid = _busid(req.args.get("busid"))
    seconds = _seconds(req.args.get("seconds"))
    req.what = f"{busid} for {seconds} s"
    return lending(h).renew(busid, _text(req.args.get("lease"), "lease", TEXT_MAX), seconds)
