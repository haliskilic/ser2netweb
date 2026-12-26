"""Exclusive mode: a CAN bus's USB adapter lent to one developer PC at a time over USB/IP, so
the vendor's own tools there (for a Kvaser Leaf: its driver, CanKing, CANlib) use it as if
it were plugged in. Linux only, with the root helper; a bus's `lend` section switches it on
(off by default). On Windows the adapter can be shared by hand with usbipd-win.

How a lending goes:
  1. A user with the operator role takes a lease of the bus's adapter (REST: POST
     /api/v1/can/buses/{id}/lend), for some minutes (at most lend.max_minutes), for the
     address of their PC (the request's, or one the request names). The answer has the
     command lines that attach it (Linux `usbip attach`, Windows usbip-win2) with a bus id
     of its own: the device's bus id and a random part ("1-2.k3f9a2x7q8m4"). The bus's hub
     stops: the bus shows "lent" ("lent to <user> from <ip> until HH:MM").
  2. The client connects to the USB/IP listener (usbip.py): only the lease's address gets
     the device in a device list, and an import must name the lease's bus id, come from
     its address and be in its time. Then the helper binds the device to usbip-host and
     hands the connection to the kernel (usb.export) and the client has the adapter.
  3. It ends when the user gives it back (DELETE), when its time is over, or when the
     client went away (usbip_status) and did not attach again within lend.reattach_seconds
     (usbip-win2 attaches again by itself after a network glitch); a device unplugged ends
     it at once. A lease taken with a personal access token also ends once the REST API
     refuses that token (switched off, revoked, expired, its account gone or unable to
     sign in) or it acts below operator, and one taken in the web UI once its account is
     gone, can't sign in or is below operator (holder_problem; looked at every second, but
     not while a change of the configuration is under way, which may still be rolled
     back). Such a lease never runs past its token's expiry. The helper gives the device
     back to its driver, the CAN interface comes back and the bus's hub starts again with
     the bus's settings.

The helper keeps an export going on its own (and ends it at its time) while ser2netweb
restarts; a restarted ser2netweb takes such leases over from the helper's usb.status (not
the personal access token one was taken with: such a lease follows its account then, as a
web UI one, or runs to its end). A lease nobody attached yet lives in ser2netweb only.

After the import the client talks to kernel code without authentication or encryption
(USB/IP has neither): lend to trusted machines on the LAN, or through an SSH tunnel
(lend.bind_ip 127.0.0.1, the lease for 127.0.0.1).
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import hmac
import ipaddress
import os
import secrets
import socket
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional

from .. import clockwatch
from ..config import ROLE_RANK, canonical_ip, client_networks, host_port
from ..devtokens import owner_rests
from ..engine.netguard import RefusalLog
from . import helperclient
from .config import LEND_PORT, CanBusConfig
from .usbip import ST_DEV_BUSY, ST_NA, ST_NODEV, ST_OK, UsbipServer

if TYPE_CHECKING:
    from ..config import AppConfig, PersonalToken
    from ..state import AppState
    from .manager import CanManager

TICK_S = 1.0           # how often leases are looked at
POLL_S = 2.0           # how often an attached lease's usbip_status is read
RETRY_BIND_S = 10.0    # a listener that could not bind tries again this often
IMPLICIT_WAIT_S = 15.0 # an attach without a lease waits this long for the bus to stop
DEFAULT_MINUTES = 60   # a lease asked for without a time (at most lend.max_minutes)
# (no 0/o, 1/l: read out loud, typed; no i: in a Turkish locale i/I fold to İ/ı)
KVASER_VENDOR = "0bfd"
LEASE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
LEASE_PART = 12        # characters of the random part of a lease's bus id: 59 bits
WINDOWS_ROUTE = ("Lending an adapter over USB/IP needs a Linux computer; on Windows share it "
                 "by hand with usbipd-win (https://github.com/dorssel/usbipd-win).")
LENT_STATES = ("reserved", "attaching", "attached", "detached")
CHECK_S = 60.0         # what the helper said of a bus's adapter holds this long (check())
CHECK_FAILED_S = 5.0   # ... when it stood in the way (an adapter unplugged a moment ago)
NO_USBIP_HOST = ("The kernel module usbip-host is not loaded on this computer (sudo modprobe "
                 "usbip-host).")


class LendError(Exception):
    """A lease that can't be taken or given back: `code` (an API error code: not_found,
    conflict, forbidden, invalid_parameter) and an English sentence."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def clock_text(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


def ip_allowed(entries: list[str], ip: str) -> bool:
    """Whether `ip` is in an allowed_client_ips list ([] = everyone)."""
    if not entries:
        return True
    nets, _ignored = client_networks(entries)
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr.version == n.version and addr in n for n in nets)


def read_usbip_status(busid: str, sysfs: str = "/sys") -> Optional[int]:
    """The device's usbip_status (sysfs, readable by anyone): 2 while a client has it; 1, 3
    or None (not bound to usbip-host) else."""
    try:
        with open(os.path.join(sysfs, "bus", "usb", "devices", busid, "usbip_status"),
                  encoding="ascii") as fh:
            return int(fh.read(16).strip())
    except (OSError, ValueError):
        return None


def usb_behind(iface: str, sysfs: str = "/sys") -> Optional[bool]:
    """Whether a USB device is behind the network interface `iface` (sysfs, readable by
    anyone): False for one without (vcan, a controller built into the computer), None when
    there is no such interface now (unplugged, lent out)."""
    if not iface or "/" in iface or iface in (".", ".."):
        return None
    net = os.path.join(sysfs, "class", "net", iface)
    if not os.path.exists(net):
        return None
    device = os.path.join(net, "device")
    if not os.path.exists(device):
        return False
    p = os.path.realpath(device)
    while p != os.path.dirname(p):
        if os.path.exists(os.path.join(p, "idVendor")):
            return True
        p = os.path.dirname(p)
    return False


def holder_problem(cfg: AppConfig, lease: Lease, now: float,
                   state: Optional[AppState] = None) -> str:
    """Why the holder of `lease` may not hold it any more ("" while it may), for the end's
    reason: a lease taken with a personal access token ends once the REST API refuses that
    token (web/auth.acting_token; with `state` also while its account rests) or it acts below
    operator; one taken in the web UI (or taken over after a restart by an account) once its
    account is gone, can't sign in or is below operator. A named API token's lease and an open-access visitor's have no check."""
    operator = ROLE_RANK["operator"]
    if lease.token:
        if cfg.personal_tokens_enabled is not True:
            why = "personal access tokens were switched off"
        elif (token := next((t for t in cfg.personal_tokens if t.id == lease.token),
                            None)) is None:
            why = ("the token was revoked" if cfg.get_user(lease.user) is not None else
                   "the token's account was deleted")
        elif token.expired(now):
            why = "the token expired"
        elif (owner := cfg.token_owner(token)) is None:
            why = "the token's account is gone or can't sign in"
        elif min(ROLE_RANK.get(owner.role, 0), ROLE_RANK.get(token.role, 0)) < operator:
            why = "the token acts below operator now"
        elif state is not None and owner_rests(state, owner, token.created,
                                               cfg.personal_token_idle_days):
            why = f"its account has not signed in for {cfg.personal_token_idle_days} days"
        else:
            return ""
        return f"{lease.token_label or lease.user}: {why}"
    if lease.account:
        user = cfg.get_user(lease.user)
        if user is None:
            why = "the account was deleted"
        elif not cfg.source_enabled(user):
            why = "the account can't sign in"
        elif ROLE_RANK.get(user.role, 0) < operator:
            why = "the account is below operator now"
        else:
            return ""
        return f"{lease.user}: {why}"
    return ""


def no_helper() -> str:
    return ("Lending needs the ser2netweb helper (a root service, ser2netweb-helper): it is "
            f"not running or not reachable at {helperclient.socket_path()}.")


def new_token() -> str:
    return "".join(secrets.choice(LEASE_ALPHABET) for _ in range(LEASE_PART))


@dataclasses.dataclass
class Lease:
    id: str
    bus: str              # the bus id
    user: str             # who took it (an API token's audit label, an account)
    client: str           # the address the developer PC attaches from
    name: str             # the bus id string the client asks for (has the secret part)
    busid: str            # the device's bus id
    vid: str
    pid: str
    serial: str
    product: str = ""
    since: float = 0.0
    until: float = 0.0
    state: str = "reserved"           # reserved | attaching | attached | detached
    attached_since: Optional[float] = None
    detached_at: Optional[float] = None
    peer: str = ""                    # ip:port of the attached client
    attaches: int = 0
    record: dict[str, Any] = dataclasses.field(default_factory=dict)  # the USB/IP record
    implicit: bool = False            # made by an attach without a lease (require_lease off)
    # the personal access token it was taken (or last extended) with: its id and audit name
    token: str = ""
    token_label: str = ""
    account: bool = False             # taken (or last extended) by a signed-in account

    def text(self) -> str:
        return f"lent to {self.user} from {self.client} until {clock_text(self.until)}"

    def view(self, secret: bool = False) -> dict[str, Any]:
        """JSON; `secret`: with the bus id to attach (for the lease's holder only)."""
        out: dict[str, Any] = {
            "id": self.id, "user": self.user, "client": self.client, "since": self.since,
            "until": self.until, "until_text": clock_text(self.until), "state": self.state,
            "attached_since": self.attached_since, "detached_at": self.detached_at,
            "peer": self.peer, "attaches": self.attaches, "text": self.text(),
            "device": {"busid": self.busid, "vid": self.vid, "pid": self.pid,
                       "serial": self.serial, "product": self.product},
            "implicit": self.implicit}
        if secret:
            out["attach_busid"] = self.name
        return out


# usbip-win2's client where its installer puts it: a prompt opened before the install has
# no usbip.exe on its PATH (PowerShell; usbip-win2 0.9.8 attaches without administrator)
USBIP_WIN = r'& "C:\Program Files\USBip\usbip.exe"'


def commands(lease: Lease, host: str, port: int) -> dict[str, list[str]]:
    """The command lines that attach and detach the lent adapter on the developer PC."""
    opt = "" if port == LEND_PORT else f" --tcp-port {port}"
    return {
        "linux": ["sudo modprobe vhci-hcd",
                  f"sudo usbip{opt} attach -r {host} -b {lease.name}"],
        "linux_detach": ["sudo usbip port", "sudo usbip detach -p <port>"],
        "windows": [f"{USBIP_WIN}{opt} attach -r {host} -b {lease.name}"],
        # (usbip-win2 attaches again by itself when the connection breaks, which carries a
        # lease over a short cable pull; once the lease is over, --stop ends those tries)
        "windows_detach": [f"{USBIP_WIN} port", f"{USBIP_WIN} detach -p <port>",
                           f"{USBIP_WIN}{opt} attach -r {host} -b {lease.name} --stop"],
    }


def _device_text(d: dict[str, Any]) -> str:
    return (f"{d.get('product') or 'USB device'} ({d.get('vid')}:{d.get('pid')}, serial "
            f"{d.get('serial') or 'none'}, bus id {d.get('busid')})")


def _by_match(devices: list[dict[str, Any]], key: str, wanted: str) -> list[dict[str, Any]]:
    """The devices whose `key` (busid, serial) is `wanted`, as socketcan.resolve() reads it:
    also without the ":N" of a channel (the whole device is lent), and a Kvaser by the serial
    number alone (27449 for 014244-27449)."""
    def fits(text: str) -> list[dict[str, Any]]:
        out = [d for d in devices if d.get(key) == text]
        if out or key != "serial" or not text.isdigit():
            return out
        ends = [(d, str(d.get("serial") or "").rpartition("-")[2]) for d in devices
                if str(d.get("vid", "")).lower() == KVASER_VENDOR]
        return [d for d, end in ends if end.isdigit() and int(end) == int(text)]
    found = fits(wanted)
    base, sep, n = wanted.rpartition(":")
    return found or (fits(base) if sep and n.isdigit() else [])


def resolve(bus: CanBusConfig, devices: list[dict[str, Any]]
            ) -> tuple[Optional[dict[str, Any]], str]:
    """The USB device of the bus's adapter among the helper's allow-listed devices (its
    usb.status): by adapter.match.usb_path, else match.serial, else the network interface
    (adapter.channel) one of its interfaces made. (device, "") or (None, why not)."""
    present = [d for d in devices if d.get("present", True) and isinstance(d.get("busid"), str)]
    a = bus.adapter
    if a.match.usb_path:
        found = _by_match(present, "busid", a.match.usb_path)
        how = f"at USB path {a.match.usb_path}"
    elif a.match.serial:
        found = _by_match(present, "serial", a.match.serial)
        how = f"with serial {a.match.serial}"
    elif a.channel:
        found = [d for d in present if any(
            a.channel in (i.get("net") or []) for i in d.get("interfaces") or []
            if isinstance(i, dict))]
        how = f"behind {a.channel}"
    else:
        found, how = [], "of this bus"
    if len(found) == 1:
        return found[0], ""
    if found:
        return None, f"More than one USB device {how}: set adapter.match.serial."
    shown = "; ".join(_device_text(d) for d in present) or "none"
    return None, (f"The helper has no USB device {how} on its allow-list (/etc/ser2netweb/"
                  f"helper.json, \"usb\"); the allow-listed ones here: {shown}.")


def _with_problem(why: str, status: dict[str, Any]) -> str:
    problem = status.get("allow_problem")
    return f"{why} The helper says: {problem}" if isinstance(problem, str) and problem else why


class _Endpoint:
    """The registry one listener asks (usbip.Registry): the buses lending on its address."""

    def __init__(self, service: LendService, key: tuple[str, int]) -> None:
        self.service, self.key = service, key

    def admits(self, ip: str) -> bool:
        return self.service.admits(self.key, ip)

    def devlist(self, ip: str) -> list[tuple[str, dict[str, Any]]]:
        return self.service.devlist(self.key, ip)

    def attach(self, ip: str, port: int, busid: str,
               conn: socket.socket) -> tuple[int, Optional[dict[str, Any]]]:
        return self.service.attach(self.key, ip, port, busid, conn)


CLOCK_STEP_S = 2.0       # the system clock ran this much apart from the steady one: it was set


class LendService:
    """The leases of the CAN buses' adapters and the USB/IP listeners (CanManager.lend).
    Coroutines run on the event loop; the listeners' threads call admits / devlist /
    attach. Nothing runs while no bus lends."""

    def __init__(self, manager: CanManager, *,
                 helper: Optional[Callable[[], Optional[helperclient.HelperClient]]] = None,
                 clock: Callable[[], float] = time.time,
                 steady: Optional[Callable[[], float]] = None,
                 platform: str = sys.platform,
                 usbip_status: Optional[Callable[[str], Optional[int]]] = None,
                 sysfs: str = "/sys") -> None:
        self.manager = manager
        self.helper = helper or helperclient.get
        self.clock = clock
        # the leases' times are of the system clock (people read them); when that is set,
        # they move along (now()): a lease lasts as long as it was taken for
        self.steady = steady or (clockwatch.steady if clock is time.time else clock)
        self._ahead = self.clock() - self.steady()
        # (read in sysfs, so an attached lease costs no helper request: those are logged)
        self.usbip_status = usbip_status or read_usbip_status
        self.linux = platform.startswith("linux")
        self.sysfs = sysfs
        self.leases: dict[str, Lease] = {}            # bus id -> its lease
        # bus id -> (when, why not or "") of the helper's last word on its adapter
        self._checked: dict[str, tuple[float, str]] = {}
        self.servers: dict[tuple[str, int], UsbipServer] = {}
        self.bind_errors: dict[tuple[str, int], str] = {}
        self._buses: dict[str, CanBusConfig] = {}     # the lending buses (copies)
        self._lock = threading.Lock()                 # the two above, for the threads
        self._ops: Optional[asyncio.Lock] = None      # take / give back / end: one at a time
        self._tick_lock: Optional[asyncio.Lock] = None  # serialize overlapping tick() calls
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None
        self._last_poll = 0.0
        self._last_bind = 0.0
        self._refused = RefusalLog(self.log)

    # ---------------------------------------------------------------- small things
    def now(self) -> float:
        """The system clock. After a step of it (NTP on a board without an RTC, a clock set by
        hand) the leases' ends and the times waited from are moved by as much first."""
        now = self.clock()
        ahead = now - self.steady()
        step = ahead - self._ahead
        if abs(step) < CLOCK_STEP_S:
            return now
        with self._lock:
            step, self._ahead = ahead - self._ahead, ahead
            if abs(step) < CLOCK_STEP_S:    # (another thread was first)
                return now
            for lease in self.leases.values():
                lease.until += step
                if lease.detached_at is not None:
                    lease.detached_at += step
            self._last_poll += step
            self._last_bind += step
        return now

    def log(self, msg: str) -> None:
        self.manager.log(f"CAN lending: {msg}")

    def _bus_log(self, bus_id: str, msg: str, warning: bool = False) -> None:
        bus = self.manager.state.config.get_can_bus(bus_id)
        if bus is None:
            self.log(msg)
            return
        lg = self.manager.bus_logger(bus)
        (lg.warning if warning else lg.info)(f"lending: {msg}")

    def _audit(self, lease: Lease, action: str, detail: str, peer: str = "") -> None:
        bus = self.manager.state.config.get_can_bus(lease.bus)
        name = bus.label() if bus is not None else lease.bus
        self.manager.state.audit(peer or lease.client, action, f"{name}: {detail}",
                                 user=lease.user)

    def _history(self, lease: Lease, what: str, **details: Any) -> None:
        """A LINE_EVENT in the bus's traffic history (its hub does not run while lent)."""
        from .history import bus_event
        bus_event(self.manager.state, lease.bus, what, lease.user, client=lease.client,
                  busid=lease.busid, until=lease.until, **details)

    def _ops_lock(self) -> asyncio.Lock:
        if self._ops is None:
            self._ops = asyncio.Lock()
        return self._ops

    def _tick_mutex(self) -> asyncio.Lock:
        if self._tick_lock is None:
            self._tick_lock = asyncio.Lock()
        return self._tick_lock

    def is_lent(self, bus_id: str) -> bool:
        return bus_id in self.leases

    def lease(self, bus_id: str) -> Optional[Lease]:
        return self.leases.get(bus_id)

    def problem(self, bus: CanBusConfig) -> str:
        """Why the bus's adapter can't be lent now by its settings and the listener (""
        when nothing there stands in the way; the helper is asked when a lease is taken;
        why_not() says more)."""
        if not self.linux:
            return WINDOWS_ROUTE
        if bus.lend.enabled is not True:
            return "Lending is off for this CAN bus (lend.enabled)."
        if not bus.enabled:
            return "The CAN bus is switched off."
        if bus.adapter.backend == "sim":
            return "The simulated bus has no USB adapter."
        key = (bus.lend.bind_ip, bus.lend.port)
        if key in self.bind_errors:
            return (f"The USB/IP listener on {host_port(*key)} could not start: "
                    f"{self.bind_errors[key]}.")
        return ""

    def local_problem(self, bus: CanBusConfig) -> str:
        """What this computer shows without the helper that stands in the way (Linux):
        python-can's virtual bus, an interface with no USB device behind it, usbip-host not
        loaded. "" when nothing is seen."""
        a = bus.adapter
        if a.backend == "pythoncan" and a.pythoncan.interface == "virtual":
            return "python-can's virtual bus has no USB adapter."
        if a.backend in ("socketcan", "auto") and not (a.match.serial or a.match.usb_path) \
                and usb_behind(a.channel, self.sysfs) is False:
            return (f"{a.channel} has no USB device behind it (a virtual CAN interface such "
                    "as vcan, or a controller built into the computer): only a USB adapter "
                    "can be lent.")
        drivers = os.path.join(self.sysfs, "bus", "usb", "drivers")
        if os.path.isdir(drivers) and not os.path.isdir(os.path.join(drivers, "usbip-host")):
            return NO_USBIP_HOST
        return ""

    def why_not(self, bus: CanBusConfig) -> str:
        """Why the bus's adapter can't be lent now, as far as is known without asking
        anybody: problem(), local_problem(), and what the helper said within the last
        CHECK_S (check(), a lease refused). "" when nothing is known to stand in the way."""
        return self.problem(bus) or self.local_problem(bus) or self._said(bus)

    def _said(self, bus: CanBusConfig) -> str:
        """What the helper said within the last CHECK_S stands in the way ("" if nothing)."""
        seen = self._checked.get(bus.id)
        if seen is not None and self._fresh(seen):
            return seen[1]
        return ""

    def _fresh(self, seen: tuple[float, str]) -> bool:
        """Whether what the helper said still holds: a refusal briefly (it may be a moment's,
        as an adapter unplugged and plugged in again), a clear answer CHECK_S."""
        return 0 <= self.now() - seen[0] < (CHECK_FAILED_S if seen[1] else CHECK_S)

    async def check(self, bus: CanBusConfig) -> None:
        """Asks the helper (its usb.status) whether the bus's adapter can be lent, unless
        that is known from the last CHECK_S or something else stands in the way already:
        the lending's view and the bus's status then say why not before anybody tries
        (take() asks again). Called where the lending is shown (GET .../lend)."""
        if bus.id in self.leases or self.problem(bus) or self.local_problem(bus):
            return
        seen = self._checked.get(bus.id)
        if seen is not None and self._fresh(seen):
            return
        self._checked[bus.id] = (self.now(), seen[1] if seen is not None else "")  # (asking)
        why = await asyncio.to_thread(self._ask, bus)
        self._checked[bus.id] = (self.now(), why)

    def _ask(self, bus: CanBusConfig) -> str:
        """check()'s question to the helper (blocking): why not, or ""."""
        client = self.helper()
        if client is None:
            return no_helper()
        try:
            status = client.usb_status()
        except helperclient.HelperError as e:
            return str(e)
        return self._device(bus, status)[1]

    def _device(self, bus: CanBusConfig, status: dict[str, Any]
                ) -> tuple[Optional[dict[str, Any]], str]:
        """The bus's USB device in the helper's usb.status, when it can be lent now: (the
        device, "") or (None, why not)."""
        if not status.get("usbip_host"):
            return None, NO_USBIP_HOST
        devices = [d for d in status.get("devices") or [] if isinstance(d, dict)]
        dev, why = resolve(bus, devices)
        if dev is None:
            return None, _with_problem(why, status)
        if dev.get("export"):
            return None, f"The helper has lent {dev['busid']} out already."
        with self._lock:
            others = list(self.leases.values())
        for other in others:
            if other.busid == dev["busid"]:
                return None, (f"The adapter at {other.busid} is {other.text()} (CAN bus "
                              f"{other.bus}).")
        return dev, ""

    def _refusal(self, bus: CanBusConfig, why: str) -> LendError:
        """A lease refused for what the helper said (the error to raise), which is the
        bus's why_not() for CHECK_S."""
        self._checked[bus.id] = (self.now(), why)
        return LendError("conflict", why)

    def snapshot_part(self, bus: CanBusConfig) -> Optional[dict[str, Any]]:
        """The `lend` part of the bus's status (None when it doesn't lend)."""
        lease = self.leases.get(bus.id)
        if lease is None and bus.lend.enabled is not True:
            return None
        return {"enabled": bus.lend.enabled is True, "lent": lease is not None,
                "listen": host_port(bus.lend.bind_ip, bus.lend.port),
                "lease": lease.view() if lease is not None else None,
                "text": lease.text() if lease is not None else "",
                "problem": self.why_not(bus) if lease is None else ""}

    def view(self, bus: CanBusConfig, caller: str) -> dict[str, Any]:
        """GET .../lend: the bus's lending and its lease (with the bus id to attach for the
        lease's holder). `retry`: the problem is what the helper said a while ago (taking a
        lease asks it again)."""
        lease = self.leases.get(bus.id)
        said = ""
        if lease is None:
            why = self.problem(bus) or self.local_problem(bus)
            said = "" if why else self._said(bus)
            why = why or said
        else:
            why = self.problem(bus)
        return {"bus": bus.id, "enabled": bus.lend.enabled is True,
                "available": not why and lease is None, "problem": why, "retry": bool(said),
                "listen": host_port(bus.lend.bind_ip, bus.lend.port),
                "max_minutes": bus.lend.max_minutes,
                "lease": (lease.view(secret=lease.user == caller)
                          if lease is not None else None)}

    def _helper_status(self) -> Optional[dict[str, Any]]:
        """The helper's usb.status, None without a helper (blocking)."""
        client = self.helper()
        if client is None:
            return None
        try:
            status = client.usb_status()
        except helperclient.HelperError as e:
            self.log(f"the helper's usb.status failed: {e}")
            return None
        devices = status.get("devices")
        if not isinstance(devices, list):
            return None
        status["devices"] = [d for d in devices if isinstance(d, dict)]
        return status

    # ---------------------------------------------------------------- lifecycle
    def _lending(self, buses: list[CanBusConfig]) -> dict[str, CanBusConfig]:
        if not self.linux:
            return {}
        return {b.id: b for b in buses if b.enabled and b.lend.enabled is True
                and b.adapter.backend != "sim"}

    async def recover(self, buses: list[CanBusConfig]) -> None:
        """At start-up, before the hubs start: what the helper still has lent out (by an
        earlier run of ser2netweb) becomes a lease again."""
        self._loop = asyncio.get_running_loop()
        wanted = self._lending(buses)
        if not wanted:
            return
        status = await asyncio.to_thread(self._helper_status)
        if status is None:
            return
        for d in status["devices"]:
            e = d.get("export")
            if not isinstance(e, dict) or e.get("bus") not in wanted or e.get("bus") in \
                    self.leases:
                continue
            lease = Lease(id=str(e.get("lease", "")), bus=str(e["bus"]),
                          user=str(e.get("user", "")), client=str(e.get("peer", "")),
                          name=str(e.get("name", "")), busid=str(d.get("busid", "")),
                          vid=str(d.get("vid", "")), pid=str(d.get("pid", "")),
                          serial=str(d.get("serial", "")), product=str(d.get("product", "")),
                          since=float(e.get("since") or 0), until=float(e.get("until") or 0),
                          state="attached", attached_since=float(e.get("since") or 0),
                          attaches=1, record=d.get("record") or {},
                          # (an account's: it follows its account, as a web UI one)
                          account=self.manager.state.config.get_user(
                              str(e.get("user", ""))) is not None)
            with self._lock:
                self.leases[lease.bus] = lease
            self._bus_log(lease.bus, f"still {lease.text()} (taken over from the helper)")
        self._ensure_task()

    async def apply(self, buses: list[CanBusConfig]) -> None:
        """After a change of the configuration (CanManager._apply, its lock held): the
        listeners the lending buses need; a bus that no longer lends ends its lease (its hub
        then starts with the rest)."""
        self._loop = asyncio.get_running_loop()
        wanted = self._lending(buses)
        self._checked.clear()
        with self._lock:
            self._buses = {bid: copy.deepcopy(b) for bid, b in wanted.items()}
            gone = [lease for bid, lease in self.leases.items() if bid not in wanted]
        for lease in gone:
            await self._end(lease, "lending was switched off for the bus", resume=False)
        await self._listen()
        self._ensure_task()

    async def _listen(self) -> None:
        with self._lock:
            want: dict[tuple[str, int], list[str]] = {}
            for b in self._buses.values():
                want.setdefault((b.lend.bind_ip, b.lend.port), []).append(b.id)
        for key in [k for k in self.servers if k not in want]:
            server = self.servers.pop(key)
            await asyncio.to_thread(server.stop)
            self.log(f"stopped listening on {host_port(*key)}")
        for key in [k for k in self.bind_errors if k not in want]:
            del self.bind_errors[key]
        self._last_bind = self.now()
        for key in want:
            if key in self.servers:
                continue
            server = UsbipServer(key[0], key[1], _Endpoint(self, key), self._refused)
            try:
                server.start()
            except OSError as e:
                why = e.strerror or str(e)
                if self.bind_errors.get(key) != why:
                    self.log(f"can't listen on {host_port(*key)}: {why} (tried again every "
                             f"{RETRY_BIND_S:g} s)")
                self.bind_errors[key] = why
                continue
            self.bind_errors.pop(key, None)
            self.servers[key] = server
            self.log(f"USB/IP listening on {host_port(*key)} (CAN buses "
                     f"{', '.join(sorted(want[key]))})")

    async def stop(self) -> None:
        """At shutdown: the listeners stop. What is attached stays with its client (the
        helper ends it at its time); a lease nobody attached is forgotten."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        servers = list(self.servers.values())
        self.servers.clear()
        for server in servers:
            await asyncio.to_thread(server.stop)
        with self._lock:
            self.leases.clear()
            self._buses = {}
        self.bind_errors.clear()

    def _ensure_task(self) -> None:
        running = self._task is not None and not self._task.done()
        if (self.leases or self.bind_errors) and not running:
            self._task = asyncio.get_running_loop().create_task(self._tick(), name="can-lend")

    async def _tick(self) -> None:
        while self.leases or self.bind_errors:
            await asyncio.sleep(TICK_S)
            try:
                await self.tick()
            except Exception as e:  # never ends the watch
                self.log(f"looking at the leases failed: {e!r}")
        self._task = None

    async def tick(self) -> None:
        """One look at the leases: their holders (holder_problem), their time, what the
        helper says of attached ones, a detached one past lend.reattach_seconds; a listener
        that could not bind."""
        async with self._tick_mutex():
            await self._tick_once()

    async def _tick_once(self) -> None:
        now = self.now()
        if not self._editing():  # (first: a token's expiry is also its lease's end)
            cfg = self.manager.state.config
            for lease in [x for x in self.leases.values()
                          if holder_problem(cfg, x, now, self.manager.state)]:
                await self._end_for_holder(lease)
        for lease in list(self.leases.values()):
            if now >= lease.until:
                await self._end_if(lease, self._time_over)
        attached = [x for x in self.leases.values() if x.state == "attached"]
        if attached and now - self._last_poll >= POLL_S:
            self._last_poll = now
            used = await asyncio.to_thread(
                lambda: {x.id: self.usbip_status(x.busid) == 2 for x in attached})
            if not all(used.values()):  # (only then the helper: why, and is it over)
                status = await asyncio.to_thread(self._helper_status)
                if status is not None:
                    await self._seen(status, now, {i for i, u in used.items() if not u})
        for lease in list(self.leases.values()):
            if lease.state != "detached" or lease.detached_at is None:
                continue
            if self._not_reattached(lease):
                await self._end_if(lease, self._not_reattached)
        if self.bind_errors and now - self._last_bind >= RETRY_BIND_S:
            await self._listen()

    def _time_over(self, lease: Lease) -> str:
        return "its time is over" if self.now() >= lease.until else ""

    def _not_reattached(self, lease: Lease) -> str:
        if lease.state != "detached" or lease.detached_at is None:
            return ""
        bus = self._buses.get(lease.bus)
        grace = bus.lend.reattach_seconds if bus is not None else 0
        if self.now() - lease.detached_at < grace:
            return ""
        return f"its client did not attach it again within {grace} s"

    async def _end_if(self, lease: Lease, reason: Callable[[Lease], str]) -> None:
        """End `lease` for `reason` under the lending's lock (an extension part-way through
        finishes first), if it is still the bus's lease and the reason still holds."""
        async with self._ops_lock():
            if self.leases.get(lease.bus) is lease and (why := reason(lease)):
                await self._end(lease, why)

    def _editing(self) -> bool:
        """Is a change of the configuration under way (state.edit_config)? Until it is
        saved it may still be rolled back, so what it says of the holders waits."""
        lock = getattr(self.manager.state, "config_lock", None)
        return lock is not None and lock.locked()

    async def _end_for_holder(self, lease: Lease) -> None:
        """End `lease` for what holder_problem finds, under the lending's lock (an
        extension part-way through finishes first and may have changed the holder's
        token), if it is still the bus's lease and that still holds."""
        async with self._ops_lock():
            if self.leases.get(lease.bus) is not lease or self._editing():
                return
            if why := holder_problem(self.manager.state.config, lease, self.now(),
                                     self.manager.state):
                await self._end(lease, why)

    async def _seen(self, status: dict[str, Any], now: float, ids: set[str]) -> None:
        """What the helper says of the attached leases `ids` whose device is not in use:
        one it gave back is detached (or over), one it still has is looked at again."""
        exported = {e.get("lease") for d in status["devices"]
                    if isinstance(e := d.get("export"), dict)}
        ended = {e.get("lease"): e for e in status.get("ended") or [] if isinstance(e, dict)}
        for lease in list(self.leases.values()):
            if lease.id not in ids or lease.state != "attached" or lease.id in exported:
                continue
            reason = str(ended.get(lease.id, {}).get("reason") or "the helper gave it back")
            bus = self._buses.get(lease.bus)
            if reason in ("unplugged", "time over") or bus is None or \
                    not bus.lend.reattach_seconds:
                await self._end(lease, f"the helper gave it back: {reason}")
                continue
            with self._lock:
                lease.state, lease.detached_at = "detached", now
            self._bus_log(lease.bus, f"{lease.client} let go of the adapter ({reason}); the "
                                     f"lease waits {bus.lend.reattach_seconds} s for it to "
                                     "attach again")
            self._audit(lease, "can_lend_detach", reason)

    # ---------------------------------------------------------------- take, give back, end
    async def take(self, bus_id: str, *, user: str, client: str = "",
                   minutes: Optional[int] = None, token: Optional[PersonalToken] = None,
                   account: bool = False) -> tuple[Lease, bool]:
        """A lease of the bus's adapter for `user` at the address `client` (the lease, and
        whether it is new: the holder asking again extends it). `token`: the personal access
        token it is taken or extended with, `account`: by a signed-in account in the web UI;
        the lease then ends with them (holder_problem), and never runs past the token's
        expiry. Raises LendError."""
        async with self._ops_lock():
            self._loop = asyncio.get_running_loop()
            bus = self.manager.state.config.get_can_bus(bus_id)
            if bus is None:
                raise LendError("not_found", "No CAN bus has this id.")
            if why := self.problem(bus) or self.local_problem(bus):
                raise LendError("conflict", why)
            ip = canonical_ip(client)
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                raise LendError("invalid_parameter", "client must be an IP address.") from None
            if not ip_allowed(bus.lend.allowed_client_ips, ip):
                raise LendError("forbidden", f"{ip} is not an address this bus lends its "
                                             "adapter to (lend.allowed_client_ips).")
            top = bus.lend.max_minutes
            if minutes is None:
                minutes = min(DEFAULT_MINUTES, top)
            if isinstance(minutes, bool) or not isinstance(minutes, int) or \
                    not 1 <= minutes <= top:
                raise LendError("invalid_parameter", f"minutes must be 1 to {top} "
                                                     "(lend.max_minutes).")
            now = self.now()
            until = now + minutes * 60
            if token is not None and token.expires:
                until = min(until, token.expires)
            existing = self.leases.get(bus_id)
            if existing is not None:
                if existing.user != user or existing.client != ip:
                    raise LendError("conflict", f"The adapter is {existing.text()}.")
                await self._renew(existing, until)
                # (held from now on by what extended it: another token, or the web UI)
                existing.token = token.id if token is not None else ""
                existing.token_label = token.audit_label if token is not None else ""
                existing.account = account
                return existing, False
            helper = await asyncio.to_thread(self.helper)
            if helper is None:
                raise self._refusal(bus, no_helper())
            try:
                status = await asyncio.to_thread(helper.usb_status)
            except helperclient.HelperError as e:
                raise self._refusal(bus, str(e)) from None
            dev, why = self._device(bus, status)
            if dev is None:
                raise self._refusal(bus, why)
            self._checked.pop(bus.id, None)
            lease = Lease(id=secrets.token_hex(6), bus=bus.id, user=user, client=ip,
                          name=f"{dev['busid']}.{new_token()}", busid=str(dev["busid"]),
                          vid=str(dev.get("vid", "")), pid=str(dev.get("pid", "")),
                          serial=str(dev.get("serial", "")),
                          product=str(dev.get("product", "")), since=now, until=until,
                          record=dev.get("record") or {},
                          token=token.id if token is not None else "",
                          token_label=token.audit_label if token is not None else "",
                          account=account)
            await self._begin(lease)
            return lease, True

    async def _begin(self, lease: Lease) -> None:
        with self._lock:
            self.leases[lease.bus] = lease
        try:
            await self.manager.begin_lend(lease.bus)
        except BaseException:
            with self._lock:
                self.leases.pop(lease.bus, None)
            raise
        self._history(lease, "lease-begin", product=lease.product, serial=lease.serial)
        self._bus_log(lease.bus, f"{lease.text()} ({lease.product or 'the adapter'}, bus id "
                                 f"{lease.busid}); its hub is stopped")
        self._ensure_task()

    async def _renew(self, lease: Lease, until: float) -> None:
        if lease.state in ("attaching", "attached"):
            helper = await asyncio.to_thread(self.helper)
            if helper is None:
                raise LendError("conflict", "The ser2netweb helper is not reachable: the "
                                            "lease can't be extended.")
            try:
                await asyncio.to_thread(helper.usb_renew, lease.busid, lease.id,
                                        max(1, int(until - self.now())))
            except helperclient.HelperError as e:
                raise LendError("conflict", str(e)) from None
        lease.until = until
        self._bus_log(lease.bus, f"extended: {lease.text()}")
        self._history(lease, "lease-extend")

    async def give_back(self, bus_id: str, *, user: str, admin: bool = False
                        ) -> Optional[Lease]:
        """End the bus's lease (the holder, or an admin); the lease that ended, None when
        there was none. Raises LendError."""
        async with self._ops_lock():
            lease = self.leases.get(bus_id)
            if lease is None:
                return None
            if lease.user != user and not admin:
                raise LendError("forbidden", f"The adapter is {lease.text()}: only they or "
                                             "an admin can end the lease.")
            await self._end(lease, f"given back by {user}")
            return lease

    async def _end(self, lease: Lease, reason: str, resume: bool = True) -> None:
        """The lease is over: the helper gives the device back (if it was attached), the
        bus's hub starts again (`resume`; CanManager.end_lend)."""
        with self._lock:
            if self.leases.get(lease.bus) is not lease:
                return
            del self.leases[lease.bus]
        self._checked.clear()
        if lease.attaches or lease.state == "attaching":
            helper = await asyncio.to_thread(self.helper)
            try:
                if helper is None:
                    raise helperclient.HelperError("the helper is not reachable")
                await asyncio.to_thread(helper.usb_release, lease.busid, lease.id)
            except helperclient.HelperError as e:
                self._bus_log(lease.bus, f"giving {lease.busid} back failed ({e}); the helper "
                                         "gives it back at the lease's end or when it starts "
                                         "again", warning=True)
        self._bus_log(lease.bus, f"ended ({reason}); it was {lease.text()}")
        # (the record names the holder: "given back by admin by admin" said it twice)
        self._audit(lease, "can_lend_end", reason.removesuffix(f" by {lease.user}"))
        self._history(lease, "lease-end", reason=reason)
        if resume:
            await self.manager.end_lend(lease.bus)

    # ---------------------------------------------------------------- the listeners' side
    def _at(self, key: tuple[str, int]) -> list[CanBusConfig]:
        return [b for b in self._buses.values() if (b.lend.bind_ip, b.lend.port) == key]

    def admits(self, key: tuple[str, int], ip: str) -> bool:
        with self._lock:
            buses = self._at(key)
            if any(lease.client == ip for lease in self.leases.values()
                   if lease.bus in {b.id for b in buses}):
                return True
            return any(ip_allowed(b.lend.allowed_client_ips, ip) for b in buses)

    def devlist(self, key: tuple[str, int], ip: str) -> list[tuple[str, dict[str, Any]]]:
        """What the client at `ip` may attach: its leases (under their bus id strings), and
        the adapters of buses that lend without a lease and that nobody has."""
        now = self.now()
        with self._lock:
            buses = self._at(key)
            ids = {b.id for b in buses}
            mine = [lease for lease in self.leases.values() if lease.bus in ids and
                    lease.client == ip and now < lease.until and
                    lease.state in ("reserved", "detached")]
            free = [b for b in buses if not b.lend.require_lease and b.id not in self.leases
                    and ip_allowed(b.lend.allowed_client_ips, ip)]
        if not mine and not free:
            return []
        status = self._helper_status()
        devices = status["devices"] if status is not None else []
        by_busid = {d.get("busid"): d for d in devices}
        out: list[tuple[str, dict[str, Any]]] = []
        for lease in mine:
            d = by_busid.get(lease.busid)
            if d is not None and not d.get("export") and isinstance(d.get("record"), dict):
                out.append((lease.name, d["record"]))
        for b in free:
            d, _why = resolve(b, devices)
            if d is not None and not d.get("export") and isinstance(d.get("record"), dict):
                out.append((str(d["busid"]), d["record"]))
        return out

    def _named(self, ids: set[str], name: str) -> Optional[Lease]:
        found = None
        for lease in self.leases.values():  # (compare_digest: no early exit on a prefix)
            if lease.bus in ids and hmac.compare_digest(lease.name.encode("utf-8", "replace"),
                                                        name.encode("utf-8", "replace")):
                found = lease
        return found

    def attach(self, key: tuple[str, int], ip: str, port: int, name: str,
               conn: socket.socket) -> tuple[int, Optional[dict[str, Any]]]:
        """An import of `name` by the client at ip:port (a listener's thread): checked
        against the leases, then the helper exports the device with this connection."""
        now = self.now()
        before = "reserved"
        with self._lock:
            ids = {b.id for b in self._at(key)}
            lease = self._named(ids, name)
            if lease is not None:
                why = ("the lease is for another address" if lease.client != ip else
                       "the lease's time is over" if now >= lease.until else "")
                if why:
                    self._refused(f"rejected {ip}: USB/IP import of a lent adapter: {why}")
                    return ST_NODEV, None
                if lease.state in ("attaching", "attached"):
                    return ST_DEV_BUSY, None
                before, lease.state = lease.state, "attaching"
        if lease is None:
            lease = self._implicit(key, ip, name)
            if lease is None:
                self._refused(f"rejected {ip}: USB/IP import of a bus id no lease of it names")
                return ST_NODEV, None
        helper = self.helper()
        if helper is None:
            self._bus_log(lease.bus, f"{ip} could not attach the adapter: the helper is not "
                                     "reachable", warning=True)
            self._not_attached(lease, before)
            return ST_NA, None
        conn.setblocking(True)  # (as usbipd hands it over)
        try:
            reply = helper.usb_export(
                conn, busid=lease.busid, vid=lease.vid, pid=lease.pid, serial=lease.serial,
                peer=ip, seconds=max(1, int(lease.until - now)), lease=lease.id,
                bus=lease.bus, user=lease.user, name=lease.name)
        except helperclient.HelperError as e:
            self._bus_log(lease.bus, f"{ip} could not attach the adapter: {e}", warning=True)
            self._not_attached(lease, before)
            return (ST_NODEV if isinstance(e, helperclient.HelperAdapterMissing) else ST_NA), None
        record = reply.get("device")
        if not isinstance(record, dict):
            record = lease.record
        with self._lock:
            current = self.leases.get(lease.bus) is lease
            if current:
                lease.state, lease.attached_since, lease.detached_at = "attached", now, None
                lease.peer, lease.record = f"{ip}:{port}", record
                lease.attaches += 1
        if not current:  # (it ended while the helper exported it)
            try:
                helper.usb_release(lease.busid, lease.id)
            except helperclient.HelperError:
                pass
            return ST_NA, None
        self._bus_log(lease.bus, f"attached by {ip}:{port} ({lease.text()})")
        self._audit(lease, "can_lend_attach", f"attached by {ip}:{port}", peer=ip)
        return ST_OK, record

    def _not_attached(self, lease: Lease, before: str) -> None:
        """An attach failed (a listener's thread): the lease is as before it. One that was
        made for an attach (require_lease false) and never had one that worked ends: nobody
        has the adapter, so the bus runs again."""
        with self._lock:
            lease.state = before
            if not lease.implicit or lease.attaches or self._loop is None:
                return
        try:
            asyncio.run_coroutine_threadsafe(self._end_if(lease, self._never_attached),
                                             self._loop)
        except RuntimeError:   # (the event loop has closed: a shutdown)
            pass

    @staticmethod
    def _never_attached(lease: Lease) -> str:
        # (another try may be under way by now: it ends the lease if it fails too)
        return "" if lease.attaches or lease.state != "reserved" else \
            "its client could not attach the adapter"

    def _implicit(self, key: tuple[str, int], ip: str, name: str) -> Optional[Lease]:
        """A bus that lends without a lease (require_lease false): the client at an allowed
        address attaches its adapter by the device's own bus id; that makes a lease of
        lend.max_minutes for it."""
        with self._lock:
            free = [b for b in self._at(key) if not b.lend.require_lease and
                    b.id not in self.leases and ip_allowed(b.lend.allowed_client_ips, ip)]
        if not free or self._loop is None:
            return None
        status = self._helper_status()
        if status is None:
            return None
        for bus in free:
            dev, _why = resolve(bus, status["devices"])
            if dev is None or dev.get("busid") != name or dev.get("export"):
                continue
            now = self.now()
            lease = Lease(id=secrets.token_hex(6), bus=bus.id, user=f"usbip client {ip}",
                          client=ip, name=name, busid=name, vid=str(dev.get("vid", "")),
                          pid=str(dev.get("pid", "")), serial=str(dev.get("serial", "")),
                          product=str(dev.get("product", "")), since=now,
                          until=now + bus.lend.max_minutes * 60, state="attaching",
                          record=dev.get("record") or {}, implicit=True)
            given_up = threading.Event()
            future = asyncio.run_coroutine_threadsafe(self._begin_implicit(lease, given_up),
                                                      self._loop)
            try:
                return lease if future.result(timeout=IMPLICIT_WAIT_S) else None
            except Exception as e:
                self.log(f"an attach without a lease failed: {e!r}")
                # (not cancelled: half-way, that would leave the bus stopped. It doesn't
                # begin any more, or what it began ends again)
                given_up.set()
                self._not_attached(lease, "reserved")
                return None
        return None

    async def _begin_implicit(self, lease: Lease, given_up: threading.Event) -> bool:
        async with self._ops_lock():
            if lease.bus in self.leases or given_up.is_set():
                return False
            await self._begin(lease)
            return True
