"""The privileged helper's service (ser2netweb/helper/__init__.py says what it does and
how it is asked). A thread per connection; the ops that change a link run one at a time.

An op is one function registered with @op("name"): it gets the Helper and the Request
and returns the reply's fields, or raises Refusal(code, English sentence). Programs run
through a Runner with an argument list, never a shell; tests hand the Helper their own.
The usb.* ops (lending a USB adapter over USB/IP) are in usb.py.
"""
from __future__ import annotations

import sys

if not sys.platform.startswith("linux"):
    raise ImportError("the ser2netweb helper is a Linux service")

import argparse
import dataclasses
import grp
import json
import os
import pwd
import re
import signal
import socket
import stat
import struct
import subprocess
import threading
import traceback
from collections.abc import Callable, Iterable
from typing import Any, Optional

from .. import __version__
from ..can.backend import TDC_MAX, TDC_MODES, TEST_MODES, BusSettings
from . import (ALLOW_FILE, DEFAULT_RCVBUF_MAX, MAX_LINE, PROTOCOL, RCVBUF_LIMIT,
               RESERVED_OPS, SOCKET, socket_path_problem)

PROGRAM_DIRS = ("/usr/sbin", "/usr/bin", "/sbin", "/bin")
# a Linux interface name (IFNAMSIZ 16: at most 15 characters) of the characters udev and
# the drivers use; never "-x" (an option to ip) or "." / ".." (a path in /sys)
IFNAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,14}")
HEX4 = re.compile(r"[0-9a-f]{4}")  # a USB vendor or product id
CAN_KINDS = ("can", "vcan", "vxcan")
# the modes every setting names (on, or off unless the interface says it is off already);
# the driver-test modes (backend.TEST_MODES) are named only to switch one on, or off where
# the interface says it is on: off means not asked for
MODES = (("fd", "fd"), ("listen_only", "listen-only"), ("one_shot", "one-shot"),
         ("berr_reporting", "berr-reporting"))
MAX_FDS = 4               # file descriptors one message may carry
IDLE_TIMEOUT = 60.0       # a connection that says nothing this long is closed
COMMAND_TIMEOUT = 20.0    # ip / ethtool
# how long a stop waits for the link change under way: after an interface was set down, its
# settings and "up" are two more commands (systemd gives the service 90 s)
STOP_WAIT = 2 * COMMAND_TIMEOUT + 5.0
MAX_CLIENTS = 8
IDENTIFY_MAX = 60
SO_RCVBUFFORCE = getattr(socket, "SO_RCVBUFFORCE", 33)  # (asm-generic; Python lacks the name)
AF_CAN = getattr(socket, "AF_CAN", 29)
_KIND_NAMES: dict[type, str] = {bool: "true or false", float: "a number", str: "text"}
_SETTINGS: dict[str, type] = {f.name: type(getattr(BusSettings(), f.name))
                              for f in dataclasses.fields(BusSettings)}


class Refusal(Exception):
    """An op's answer that it didn't do it: code (helper.ERRORS) and an English sentence."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclasses.dataclass
class Peer:
    pid: int
    uid: int
    gid: int


@dataclasses.dataclass
class Request:
    op: str
    args: dict[str, Any]
    peer: Peer
    fds: list[int] = dataclasses.field(default_factory=list)  # an op takes what it keeps
    what: str = ""  # for the log line: what was done


# --------------------------------------------------------------------------------------
# programs
# --------------------------------------------------------------------------------------
def find_program(name: str, dirs: Iterable[str] = PROGRAM_DIRS) -> Optional[str]:
    """The absolute path of a system program (never looked up on $PATH)."""
    for d in dirs:
        path = os.path.join(d, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class Runner:
    """Runs programs with an argument list in the C locale, never through a shell."""
    ENV = {"PATH": ":".join(PROGRAM_DIRS), "LC_ALL": "C"}

    def run(self, argv: list[str], timeout: float = COMMAND_TIMEOUT) -> tuple[int, str, str]:
        """(exit status, stdout, stderr)."""
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                               env=self.ENV, stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            return 124, "", f"{os.path.basename(argv[0])} did not finish in {timeout:.0f} s"
        except OSError as e:
            return 127, "", f"{argv[0]}: {e.strerror}"
        return p.returncode, p.stdout, p.stderr

    def spawn(self, argv: list[str]) -> subprocess.Popen:
        """A program left running (ethtool --identify blinks for its whole time)."""
        return subprocess.Popen(argv, env=self.ENV, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "no message"


def _unknown_option(text: str) -> str:
    """The option an `ip link set ... type can` did not know ("" when it knew them all):
    iproute2 prints `can: unknown option "tdc-mode"` and its usage."""
    m = re.search(r'unknown option "([^"]{1,40})"', text)
    return m.group(1) if m else ""


def _classify(text: str) -> str:
    """The error code for what ip / ethtool printed."""
    if "Cannot find device" in text or "does not exist" in text or "No such device" in text:
        return "not_found"
    if "not supported" in text or "Not supported" in text:
        return "not_supported"
    if "Invalid argument" in text or "out of range" in text or "Numerical result" in text:
        return "invalid"
    if "busy" in text:
        return "busy"
    if "Operation not permitted" in text:
        return "not_permitted"
    return "failed"


# --------------------------------------------------------------------------------------
# the allow-list
# --------------------------------------------------------------------------------------
@dataclasses.dataclass
class AllowList:
    can: list[tuple[str, str]] = dataclasses.field(default_factory=list)  # (interface, serial)
    usb: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)  # (vid, pid, serial)
    max_rcvbuf: int = DEFAULT_RCVBUF_MAX
    problem: str = ""  # why nothing (or less) is allowed; "" when it read cleanly


def load_allow_list(path: str, owner: int) -> AllowList:
    """The allow-list file: missing, not owner's, writable by group or others, unreadable or
    not the expected JSON -> nothing allowed (with the reason). An entry with an unknown
    key is left out (a misspelt key never widens it)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return AllowList(problem=f"{path} does not exist: nothing is allowed")
    except OSError as e:
        return AllowList(problem=f"{path}: {e.strerror}: nothing is allowed")
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):  # (before fdopen, which refuses a directory)
        os.close(fd)
        return AllowList(problem=f"{path} is not a file: nothing is allowed")
    with os.fdopen(fd, encoding="utf-8") as fh:
        if st.st_uid != owner or st.st_mode & 0o022:
            return AllowList(problem=f"{path} must be owned by uid {owner} and writable by "
                                     "no one else: nothing is allowed")
        try:
            data = json.loads(fh.read(1024 * 1024))
        except (ValueError, UnicodeDecodeError) as e:
            return AllowList(problem=f"{path} is not valid JSON ({e}): nothing is allowed")
    if not isinstance(data, dict):
        return AllowList(problem=f"{path} is not a JSON object: nothing is allowed")
    out, notes = AllowList(), []
    entries = data.get("can", [])
    if not isinstance(entries, list):
        notes.append('"can" is not a list')
        entries = []
    for i, entry in enumerate(entries):
        keys = set(entry) if isinstance(entry, dict) else set()
        name = entry.get("interface", "") if isinstance(entry, dict) else None
        serial = entry.get("usb_serial", "") if isinstance(entry, dict) else None
        if isinstance(serial, str):
            serial = serial.strip()   # (checked as it is kept: a blank one is no serial)
        if (not isinstance(entry, dict) or keys - {"interface", "usb_serial"}
                or not isinstance(name, str) or not isinstance(serial, str)
                or not (name or serial) or (name and not IFNAME.fullmatch(name))):
            notes.append(f"can[{i}] is left out (an object with a non-empty \"interface\" "
                         "and/or \"usb_serial\" string)")
            continue
        out.can.append((name, serial))
    usb_entries = data.get("usb", [])
    if not isinstance(usb_entries, list):
        notes.append('"usb" is not a list')
        usb_entries = []
    for i, entry in enumerate(usb_entries):
        parsed = parse_usb_entry(entry)
        if parsed is None:
            notes.append(f'usb[{i}] is left out (a string "VID:PID" or "VID:PID:serial", '
                         'in hex as lsusb shows them)')
            continue
        out.usb.append(parsed)
    cap = data.get("max_rcvbuf", DEFAULT_RCVBUF_MAX)
    if isinstance(cap, int) and not isinstance(cap, bool) and 0 <= cap <= RCVBUF_LIMIT:
        out.max_rcvbuf = cap
    else:
        notes.append(f'"max_rcvbuf" is not a number of bytes up to {RCVBUF_LIMIT}')
    out.problem = f"{path}: " + "; ".join(notes) if notes else ""
    return out


def parse_usb_entry(entry: Any) -> Optional[tuple[str, str, str]]:
    """An allow-list "usb" entry ("0bfd:0117" or "0bfd:0117:012345": hex as lsusb shows
    them) as (vid, pid, serial), or None when it is not one."""
    if not isinstance(entry, str):
        return None
    parts = entry.strip().split(":", 2)
    if len(parts) < 2:
        return None
    vid, pid = parts[0].lower(), parts[1].lower()
    serial = parts[2].strip() if len(parts) == 3 else ""
    if not (HEX4.fullmatch(vid) and HEX4.fullmatch(pid)) or (len(parts) == 3 and not serial):
        return None
    if len(serial) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in serial):
        return None
    return vid, pid, serial


def usb_serial(iface: str, sysfs: str = "/sys") -> str:
    """The USB serial number of the adapter behind a network interface ("" if none)."""
    base = os.path.realpath(os.path.join(sysfs, "devices"))
    d = os.path.realpath(os.path.join(sysfs, "class", "net", iface, "device"))
    while d.startswith(base + os.sep):
        if os.path.isfile(os.path.join(d, "idVendor")):
            try:
                with open(os.path.join(d, "serial"), encoding="utf-8", errors="replace") as fh:
                    return fh.read(256).strip()
            except OSError:
                return ""
        d = os.path.dirname(d)
    return ""


# --------------------------------------------------------------------------------------
# the CAN link
# --------------------------------------------------------------------------------------
@dataclasses.dataclass
class Link:
    kind: str = ""                     # can | vcan | vxcan | "" (not a CAN interface)
    state: str = ""                    # ERROR-ACTIVE ... BUS-OFF, STOPPED; "" when not told
    modes: Optional[set[str]] = None   # the control modes that are on (None: not told)
    supported: Optional[set[str]] = None  # those it can switch on (None: not told)
    restart_ms: Optional[int] = None


def parse_link(text: str) -> Link:
    """`ip -details -json link show dev X`'s answer (an ip without -json: nothing known)."""
    try:
        (data,) = json.loads(text)
    except (ValueError, TypeError):
        return Link(kind="?")
    info = data.get("linkinfo") if isinstance(data, dict) else None
    if not isinstance(info, dict):
        return Link()
    raw = info.get("info_data")
    can: dict[str, Any] = raw if isinstance(raw, dict) else {}

    def names(key: str) -> Optional[set[str]]:
        value = can.get(key)
        return {str(m).lower() for m in value} if isinstance(value, list) else None

    restart = can.get("restart_ms")
    modes = names("ctrlmode")
    if modes is None and can:  # (ip leaves the key out when no mode is on)
        modes = set()
    return Link(kind=str(info.get("info_kind", "")), state=str(can.get("state", "")),
                modes=modes, supported=names("ctrlmode_supported"),
                restart_ms=restart if isinstance(restart, int) else None)


def parse_settings(raw: Any) -> BusSettings:
    """BusSettings from a request: every field, each of its own type, in its range."""
    if not isinstance(raw, dict):
        raise Refusal("invalid", "settings must be a JSON object.")
    unknown = sorted(set(raw) - set(_SETTINGS))
    missing = sorted(set(_SETTINGS) - set(raw))
    if unknown or missing:
        raise Refusal("invalid", "settings must have exactly the fields of this release "
                      f"(unknown: {', '.join(unknown) or 'none'}; missing: "
                      f"{', '.join(missing) or 'none'}); restart the helper after an upgrade.")
    values: dict[str, Any] = {}
    for name, kind in _SETTINGS.items():
        v = raw[name]
        ok = (isinstance(v, bool) if kind is bool else
              isinstance(v, (int, float)) and not isinstance(v, bool) if kind is float else
              isinstance(v, str) if kind is str else
              isinstance(v, int) and not isinstance(v, bool))
        if not ok:
            what = _KIND_NAMES.get(kind, "a whole number")
            raise Refusal("invalid", f"settings.{name} must be {what}.")
        values[name] = float(v) if kind is float else v
    s = BusSettings(**values)

    def need(cond: bool, what: str) -> None:
        if not cond:
            raise Refusal("invalid", f"settings: {what}.")

    for sp in ("sample_point", "data_sample_point"):
        need(getattr(s, sp) == 0 or 0 < getattr(s, sp) < 1, f"{sp} is 0 or between 0 and 1")
    for name in ("sjw", "data_sjw"):
        need(0 <= getattr(s, name) <= 256, f"{name} is 0 to 256")
    need(0 <= s.restart_ms <= 3_600_000, "restart_ms is 0 to 3600000")
    for prefix, top in (("", 1_000_000), ("data_", 16_000_000)):
        tq = getattr(s, prefix + "tq")
        segs = [getattr(s, prefix + n) for n in ("prop_seg", "phase_seg1", "phase_seg2")]
        need(0 <= tq <= 1_000_000_000 and all(0 <= x <= 4096 for x in segs),
             f"{prefix}tq is 0 to 1000000000 ns and the {prefix}segments 0 to 4096")
        if tq:
            need(segs[1] > 0 and segs[2] > 0, f"{prefix}tq needs {prefix}phase_seg1 and "
                 f"{prefix}phase_seg2")
        elif prefix == "" or s.fd:
            rate = getattr(s, prefix + "bitrate")
            need(1 <= rate <= top, f"{prefix}bitrate is 1 to {top}")
    need(s.tdc_mode in TDC_MODES, "tdc_mode is " + ", ".join(repr(m) for m in TDC_MODES))
    for name in ("tdcv", "tdco", "tdcf"):
        need(0 <= getattr(s, name) <= TDC_MAX, f"{name} is 0 to {TDC_MAX}")
    tdc = bool(s.tdc_mode or s.tdcv or s.tdco or s.tdcf)
    need(s.fd or not (s.fd_non_iso or tdc), "fd_non_iso and the tdc settings need fd")
    need(s.tdc_mode in ("auto", "manual") or not (s.tdcv or s.tdco or s.tdcf),
         "tdcv, tdco and tdcf need tdc_mode auto or manual")
    need(s.tdc_mode != "manual" or bool(s.tdcv and s.tdco), "tdc_mode manual needs tdcv and "
         "tdco")
    need(s.tdc_mode != "auto" or not s.tdcv, "tdc_mode auto takes no tdcv")
    need(bool(s.tdco) or not s.tdcf, "tdcf needs tdco")
    return s


def can_args(s: BusSettings, link: Link) -> list[str]:
    """What follows `ip link set dev X type can`. A control mode is switched off only when
    the interface says it is on (or says nothing): switching off one the adapter lacks
    is refused by the kernel (EOPNOTSUPP) even though it is off."""
    def num(x: float) -> str:
        return f"{x:.4f}".rstrip("0").rstrip(".")

    a: list[str] = []
    if s.tq:
        a += ["tq", str(s.tq), "prop-seg", str(s.prop_seg), "phase-seg1", str(s.phase_seg1),
              "phase-seg2", str(s.phase_seg2)]
    else:
        a += ["bitrate", str(s.bitrate)]
        if s.sample_point:
            a += ["sample-point", num(s.sample_point)]
    if s.sjw:
        a += ["sjw", str(s.sjw)]
    if s.fd:
        if s.data_tq:
            a += ["dtq", str(s.data_tq), "dprop-seg", str(s.data_prop_seg), "dphase-seg1",
                  str(s.data_phase_seg1), "dphase-seg2", str(s.data_phase_seg2)]
        else:
            a += ["dbitrate", str(s.data_bitrate)]
            if s.data_sample_point:
                a += ["dsample-point", num(s.data_sample_point)]
        if s.data_sjw:
            a += ["dsjw", str(s.data_sjw)]
    for attr, mode in MODES:
        on = bool(getattr(s, attr))
        if on and link.supported is not None and mode not in link.supported:
            raise Refusal("not_supported", f"The adapter can't do {mode} mode.")
        if on or link.modes is None or mode in link.modes:
            a += [mode, "on" if on else "off"]
    for attr, mode in TEST_MODES:
        on = bool(getattr(s, attr)) and (attr != "fd_non_iso" or s.fd)
        if on and link.supported is not None and mode not in link.supported:
            raise Refusal("not_supported", f"The adapter can't do {mode} mode.")
        if on or (link.modes is not None and mode in link.modes):
            a += [mode, "on" if on else "off"]
    if s.fd and s.tdc_mode:
        a += tdc_args(s, link)
    a += ["restart-ms", str(s.restart_ms)]
    return a


def tdc_args(s: BusSettings, link: Link) -> list[str]:
    """The transmitter delay compensation part of can_args (iproute2 5.16 and later): the
    mode, and its values as whole numbers. "off" on an interface without TDC says nothing
    (there is nothing to switch off; before Linux 6.0 ip can't tell, so SocketCanBackend
    asks for off only where the kernel reports TDC: socketcan.kernel_settings). Auto
    without tdco says nothing either: the kernel then turns TDC on in auto mode itself,
    with tdco at the data sample point, where the data phase allows it (it takes
    `tdc-mode auto` only with a tdco)."""
    has = None if link.supported is None else {n for n in ("tdc-auto", "tdc-manual")
                                               if n in link.supported}
    if s.tdc_mode == "off":
        return ["tdc-mode", "off"] if has is None or has else []
    if has is not None and f"tdc-{s.tdc_mode}" not in has:
        raise Refusal("not_supported", "The adapter can't do transmitter delay compensation "
                                       f"in {s.tdc_mode} mode (tdc-{s.tdc_mode}).")
    if s.tdc_mode == "auto" and not s.tdco:
        return []
    a = ["tdc-mode", s.tdc_mode]
    if s.tdc_mode == "manual":
        a += ["tdcv", str(int(s.tdcv))]
    a += ["tdco", str(int(s.tdco))]
    if s.tdcf:
        a += ["tdcf", str(int(s.tdcf))]
    return a


# --------------------------------------------------------------------------------------
# the service
# --------------------------------------------------------------------------------------
OPS: dict[str, Callable[[Helper, Request], dict[str, Any]]] = {}


def op(name: str) -> Callable[[Callable[[Helper, Request], dict[str, Any]]],
                              Callable[[Helper, Request], dict[str, Any]]]:
    def register(fn: Callable[[Helper, Request], dict[str, Any]]
                 ) -> Callable[[Helper, Request], dict[str, Any]]:
        OPS[name] = fn
        return fn
    return register


class Helper:
    """The service on one socket. `allowed_uids`: who may connect (root and ser2netweb's
    account); `owner`: who must own the allow-list (root; the user itself in tests)."""

    def __init__(self, socket_path: str = SOCKET, allow_file: str = ALLOW_FILE,
                 allowed_uids: Iterable[int] = (0,), owner: int = 0,
                 runner: Optional[Runner] = None, sysfs: str = "/sys",
                 log: Callable[[str], None] = print, group: Optional[int] = None,
                 rcvbuf_families: Iterable[int] = (AF_CAN,),
                 force_rcvbuf: Optional[Callable[[socket.socket, int], None]] = None,
                 ip: Optional[str] = None, ethtool: Optional[str] = None):
        self.socket_path = socket_path
        self.allow_file = allow_file
        self.allowed_uids = set(allowed_uids)
        self.owner = owner
        self.runner = runner or Runner()
        self.sysfs = sysfs
        self.log = log
        self.group = group
        self.rcvbuf_families = set(rcvbuf_families)
        self.force_rcvbuf = force_rcvbuf or (
            lambda sock, size: sock.setsockopt(socket.SOL_SOCKET, SO_RCVBUFFORCE, size))
        self.ip = ip if ip is not None else find_program("ip")
        self.ethtool = ethtool if ethtool is not None else find_program("ethtool")
        self.lock = threading.Lock()          # one link change at a time
        self.identifying: dict[str, Any] = {}  # iface -> its running ethtool
        self.usb: Any = None                   # usb.UsbLending, made when first needed
        self._clients = threading.BoundedSemaphore(MAX_CLIENTS)
        self._listener: Optional[socket.socket] = None
        self._stopping = threading.Event()  # (set as serve_forever ends: connections end)
        self._stop_asked = False            # stop() was called
        self._closed = False                # close() ended the link changes
        self.stop_signal: Optional[int] = None  # the signal that asked for it first

    # --- the socket ---------------------------------------------------------------
    def bind(self) -> socket.socket:
        """Listen on socket_path (0660; group `group`), replacing a stale socket file."""
        if why := socket_path_problem(self.socket_path):
            raise SystemExit(f"can't listen on {self.socket_path}: {why} (--socket: a "
                             "shorter one)")
        parent = os.path.dirname(self.socket_path)
        if not os.path.isdir(parent):
            os.makedirs(parent, mode=0o750, exist_ok=True)
            if self.group is not None:
                os.chown(parent, -1, self.group)
        try:
            st = os.lstat(self.socket_path)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(st.st_mode):
                raise SystemExit(f"{self.socket_path} exists and is not a socket")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(self.socket_path)
            except OSError:
                os.unlink(self.socket_path)  # nothing listens: a stopped helper's
            else:
                raise SystemExit(f"another helper listens on {self.socket_path}")
            finally:
                probe.close()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o117)
        try:
            srv.bind(self.socket_path)
        finally:
            os.umask(old)
        os.chmod(self.socket_path, 0o660)
        if self.group is not None and os.stat(self.socket_path).st_gid != self.group:
            os.chown(self.socket_path, -1, self.group)
        srv.listen(16)
        self._listener = srv
        return srv

    def serve_forever(self) -> None:
        srv = self._listener or self.bind()
        self.log(f"ser2netweb helper {__version__} listening on {self.socket_path} "
                 f"(allow-list {self.allow_file}; peers: uid "
                 f"{', '.join(map(str, sorted(self.allowed_uids)))})")
        try:
            while not self._stop_asked:
                try:
                    conn, _addr = srv.accept()
                except OSError:
                    if self._stop_asked:
                        break
                    raise
                threading.Thread(target=self._connection, args=(conn,), daemon=True,
                                 name="helper-client").start()
        finally:
            self._stopping.set()
            if self.stop_signal is not None:
                self.log(f"stopping ({signal.Signals(self.stop_signal).name})")
            self.close()

    def stop(self, signum: Optional[int] = None) -> None:
        """Ends serve_forever (`signum`: the signal that asks, which it then logs).

        Called from the SIGTERM / SIGINT handler, so it only sets flags and shuts the
        listener down, which wakes accept(): no output, no lock. A handler that printed
        failed with "RuntimeError: reentrant call" when another signal came while its
        print() waited (a busy journal), and a lock it took could already be held by the
        code it interrupted."""
        if signum is not None and self.stop_signal is None:
            self.stop_signal = signum
        self._stop_asked = True
        listener = self._listener
        if listener is not None:
            try:
                listener.shutdown(socket.SHUT_RDWR)  # wakes accept()
            except OSError:
                pass

    def close(self) -> None:
        if self.usb is not None:
            self.usb.stop()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass
        if not self._closed:
            # the process ends after this: an interface set down is set up again first, and
            # no other change begins (the lock is kept)
            self._closed = self.lock.acquire(timeout=STOP_WAIT)
            if not self._closed:
                self.log(f"a change is still under way after {STOP_WAIT:g} s: ending it")

    # --- a connection --------------------------------------------------------------
    @staticmethod
    def peer_of(conn: socket.socket) -> Peer:
        raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", raw)
        return Peer(pid, uid, gid)

    def _send(self, conn: socket.socket, reply: dict[str, Any]) -> None:
        conn.sendall(json.dumps(reply, separators=(",", ":")).encode() + b"\n")

    def _connection(self, conn: socket.socket) -> None:
        fds: list[int] = []
        try:
            peer = self.peer_of(conn)
            if peer.uid not in self.allowed_uids:
                self.log(f"refused a connection from pid {peer.pid}, uid {peer.uid} (only uid "
                         f"{', '.join(map(str, sorted(self.allowed_uids)))} may connect)")
                self._send(conn, {"id": None, "ok": False, "error": "not_permitted",
                                  "detail": f"uid {peer.uid} may not use the ser2netweb "
                                            "helper."})
                return
            if not self._clients.acquire(blocking=False):
                self._send(conn, {"id": None, "ok": False, "error": "busy",
                                  "detail": "The helper has too many connections."})
                return
            try:
                conn.settimeout(IDLE_TIMEOUT)
                buf = b""
                while not self._stopping.is_set():
                    while b"\n" not in buf:
                        if len(buf) > MAX_LINE:
                            self._send(conn, {"id": None, "ok": False, "error": "invalid",
                                              "detail": f"A request is at most {MAX_LINE} "
                                                        "bytes on one line."})
                            return
                        data, got, flags, _addr = socket.recv_fds(conn, 65536, MAX_FDS)
                        fds += got
                        if flags & socket.MSG_CTRUNC:
                            self._send(conn, {"id": None, "ok": False, "error": "invalid",
                                              "detail": f"At most {MAX_FDS} file descriptors "
                                                        "per request."})
                            return
                        if not data:
                            return
                        buf += data
                    line, buf = buf.split(b"\n", 1)
                    reply = self.handle(line, fds, peer)
                    for fd in fds:  # what the request didn't take
                        os.close(fd)
                    fds = []
                    self._send(conn, reply)
            finally:
                self._clients.release()
        except (OSError, ValueError):
            pass  # the peer went away or sent nonsense ancillary data
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            conn.close()

    def handle(self, line: bytes, fds: list[int], peer: Peer) -> dict[str, Any]:
        """The reply to one request line (`fds`: the descriptors that came with it; an op
        removes the ones it keeps)."""
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            obj = None
        if not isinstance(obj, dict):
            self.log(f"invalid request (pid {peer.pid}, uid {peer.uid})")
            return {"id": None, "ok": False, "error": "invalid",
                    "detail": "A request is a JSON object on one line."}
        rid = obj.get("id")
        if isinstance(rid, bool) or not isinstance(rid, (int, str)):
            rid = None
        name = obj.get("op")
        req = Request(op=name if isinstance(name, str) else "", args=obj, peer=peer, fds=fds)
        try:
            fn = OPS.get(req.op)
            if fn is None:
                if req.op in RESERVED_OPS:
                    raise Refusal("not_supported", f"{req.op} is not in this release of the "
                                                   "helper.")
                raise Refusal("unknown_op", f"There is no op {req.op[:64]!r}.")
            self._reap()
            reply: dict[str, Any] = {"id": rid, "ok": True, **fn(self, req)}
            outcome = "ok"
        except Refusal as r:
            reply = {"id": rid, "ok": False, "error": r.code, "detail": r.detail}
            outcome = f"{r.code}: {r.detail}"
        except Exception as e:
            self.log("".join(traceback.format_exception(e)).rstrip())
            reply = {"id": rid, "ok": False, "error": "failed",
                     "detail": f"The helper failed: {type(e).__name__}: {e}"}
            outcome = f"failed: {type(e).__name__}: {e}"
        what = f" {req.what}" if req.what else ""
        # (a name the peer made up is logged as a quoted string: no line of its own)
        op_name = req.op if req.op in OPS or req.op in RESERVED_OPS else repr(req.op[:64])
        self.log(f"{op_name}{what}: {outcome} (pid {peer.pid}, uid {peer.uid})")
        return reply

    def _reap(self) -> None:
        for iface, proc in list(self.identifying.items()):
            if proc.poll() is not None:
                self.identifying.pop(iface, None)

    # --- what the ops share ----------------------------------------------------------
    def allow_list(self) -> AllowList:
        allow = load_allow_list(self.allow_file, self.owner)
        if allow.problem:
            self.log(f"allow-list: {allow.problem}")
        return allow

    def iface(self, req: Request) -> str:
        """The request's interface, when its name is valid and the allow-list has it."""
        name = req.args.get("iface")
        if not isinstance(name, str) or not IFNAME.fullmatch(name):
            raise Refusal("invalid", "iface must be a network interface name.")
        req.what = name
        serial = ""
        for want_name, want_serial in self.allow_list().can:
            if want_name and want_name != name:
                continue
            if want_serial:
                serial = serial or usb_serial(name, self.sysfs)
                if serial != want_serial:
                    continue
            return name
        raise Refusal("not_permitted", f"{name} is not on the helper's allow-list "
                                       f"({self.allow_file}).")

    def run(self, argv: list[str]) -> tuple[int, str]:
        """(exit status, its message) of a program."""
        rc, out, err = self.runner.run(argv)
        return rc, (err or out)

    def ip_cmd(self, *args: str) -> list[str]:
        if not self.ip:
            raise Refusal("not_supported", "The program ip (iproute2) is not installed.")
        return [self.ip, *args]

    def link(self, iface: str) -> Link:
        rc, out, err = self.runner.run(self.ip_cmd("-details", "-json", "link", "show",
                                                   "dev", iface))
        if rc != 0:
            raise Refusal(_classify(err or out), f"{iface}: {_last_line(err or out)}")
        link = parse_link(out)
        if link.kind not in (*CAN_KINDS, "?"):
            raise Refusal("not_supported", f"{iface} is not a CAN interface.")
        return link

    def set_link(self, iface: str, *args: str) -> None:
        rc, msg = self.run(self.ip_cmd("link", "set", "dev", iface, *args))
        if rc != 0:
            raise Refusal(_classify(msg), f"{iface}: ip link set {' '.join(args)}: "
                                          f"{_last_line(msg)}")

    def down_up(self, iface: str) -> None:
        self.set_link(iface, "down")
        self.set_link(iface, "up")


# --------------------------------------------------------------------------------------
# the ops
# --------------------------------------------------------------------------------------
@op("ping")
def _ping(h: Helper, req: Request) -> dict[str, Any]:
    return {"version": __version__, "protocol": PROTOCOL, "ops": sorted(OPS)}


@op("can.configure")
def _configure(h: Helper, req: Request) -> dict[str, Any]:
    iface = h.iface(req)
    settings = parse_settings(req.args.get("settings"))
    with h.lock:
        link = h.link(iface)
        if link.kind in ("vcan", "vxcan"):
            raise Refusal("not_supported", f"{iface} is a virtual CAN interface ({link.kind}): "
                                           "it has no bit timing.")
        args = can_args(settings, link)
        req.what = f"{iface}: {' '.join(args)}"
        h.set_link(iface, "down")
        rc, msg = h.run(h.ip_cmd("link", "set", "dev", iface, "type", "can", *args))
        up_rc, up_msg = h.run(h.ip_cmd("link", "set", "dev", iface, "up"))  # also on a refusal
    if rc != 0:
        if option := _unknown_option(msg):
            raise Refusal("not_supported", f"{iface}: the ip program here (iproute2) does not "
                                           f"know the option {option} (an older iproute2; "
                                           "TDC needs 5.16 or later).")
        raise Refusal(_classify(msg), f"{iface}: the adapter refused the settings: "
                                      f"{_last_line(msg)}")
    if up_rc != 0:
        raise Refusal(_classify(up_msg), f"{iface} did not come up again: "
                                         f"{_last_line(up_msg)}")
    return {}


@op("can.restart")
def _restart(h: Helper, req: Request) -> dict[str, Any]:
    """Out of bus-off now. `type can restart` is refused while restart-ms is set and does
    nothing on some adapters (Kvaser's hydra family): down + up when it is still bus-off."""
    iface = h.iface(req)
    with h.lock:
        link = h.link(iface)
        if link.kind in ("vcan", "vxcan"):
            raise Refusal("not_supported", f"{iface} is a virtual CAN interface: it has no "
                                           "bus-off.")
        if link.state and link.state != "BUS-OFF":
            return {"restarted": False, "state": link.state.lower()}
        if not link.restart_ms:
            rc, _msg = h.run(h.ip_cmd("link", "set", "dev", iface, "type", "can", "restart"))
            if rc == 0 and h.link(iface).state != "BUS-OFF":
                return {"restarted": True}
        h.down_up(iface)
    return {"restarted": True}


@op("can.flush")
def _flush(h: Helper, req: Request) -> dict[str, Any]:
    iface = h.iface(req)
    with h.lock:
        h.link(iface)
        h.down_up(iface)
    return {}


@op("can.identify")
def _identify(h: Helper, req: Request) -> dict[str, Any]:
    iface = h.iface(req)
    seconds = req.args.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int) or \
            not 1 <= seconds <= IDENTIFY_MAX:
        raise Refusal("invalid", f"seconds must be 1 to {IDENTIFY_MAX}.")
    if not h.ethtool:
        raise Refusal("not_supported", "ethtool is not installed: it blinks an adapter's LED.")
    with h.lock:
        h.link(iface)
        running = h.identifying.get(iface)
        if running is not None and running.poll() is None:
            raise Refusal("busy", f"{iface} is blinking already.")
        proc = h.runner.spawn([h.ethtool, "--identify", iface, str(seconds)])
        try:
            rc = proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            h.identifying[iface] = proc  # blinking
            return {}
    msg = proc.stderr.read() if proc.stderr is not None else ""
    if rc != 0:
        raise Refusal(_classify(msg), f"{iface}: ethtool --identify: {_last_line(msg)}")
    return {}


@op("can.rcvbuf")
def _rcvbuf(h: Helper, req: Request) -> dict[str, Any]:
    size = req.args.get("size")
    if not req.fds:
        raise Refusal("invalid", "can.rcvbuf needs the socket passed along (SCM_RIGHTS).")
    fd = req.fds.pop(0)
    try:
        sock = socket.socket(fileno=fd)
    except OSError:
        os.close(fd)
        raise Refusal("invalid", "can.rcvbuf needs a socket passed along.") from None
    try:
        req.what = f"size {size!r:.20}"
        if sock.family not in h.rcvbuf_families:
            raise Refusal("not_permitted", "Only a CAN socket's receive buffer is raised.")
        cap = h.allow_list().max_rcvbuf
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= cap:
            raise Refusal("invalid", f"size must be 1 to {cap} bytes (max_rcvbuf).")
        try:
            h.force_rcvbuf(sock, size)
        except PermissionError:
            raise Refusal("not_permitted", "The helper may not raise a receive buffer "
                                           "(it needs CAP_NET_ADMIN).") from None
        return {"size": sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)}
    finally:
        sock.close()  # the helper's copy; the peer keeps its own


# --------------------------------------------------------------------------------------
# the command line
# --------------------------------------------------------------------------------------
def _uid(user: str) -> Optional[int]:
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return None


def _gid(group: str) -> Optional[int]:
    try:
        return grp.getgrnam(group).gr_gid
    except KeyError:
        return None


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="ser2netweb helper",
        description="The privileged helper of ser2netweb (Linux, as root: "
                    "ser2netweb-helper.service): sets up the CAN interfaces its allow-list "
                    "names, for ser2netweb's account.")
    p.add_argument("--socket", default=SOCKET, help=f"where it listens (default {SOCKET})")
    p.add_argument("--allow", default=ALLOW_FILE,
                   help=f"the allow-list (default {ALLOW_FILE}; missing: nothing allowed)")
    p.add_argument("--user", default="ser2netweb",
                   help="the account that may use it besides root (default ser2netweb)")
    p.add_argument("--group", default="ser2netweb",
                   help="the socket's group (default ser2netweb)")
    args = p.parse_args(argv)

    def log(line: str) -> None:
        print(line, flush=True)

    uid = _uid(args.user)
    if uid is None:
        log(f"there is no account {args.user}: only root may use the helper")
    gid = _gid(args.group)
    if gid is None:
        log(f"there is no group {args.group}: the socket keeps the helper's own group")
    if os.geteuid() != 0:
        log("not running as root: changes to a CAN interface will fail")
    helper = Helper(args.socket, args.allow, allowed_uids={0, os.geteuid(),
                                                           *([uid] if uid is not None else [])},
                    owner=os.geteuid(), log=log, group=gid)
    if helper.ip is None:
        log("ip (iproute2) is not installed: CAN interfaces can't be set up")

    def stop(signum: int, _frame: object) -> None:
        helper.stop(signum)  # (signal-safe: serve_forever logs it as it ends)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        helper.bind()
    except OSError as e:
        log(f"can't listen on {args.socket}: {e.strerror or e}")
        return 1
    usb.start(helper)  # (what an earlier run lent out goes back; the watcher starts)
    helper.serve_forever()
    return 0


from . import usb  # (registers the usb.* ops; usb.py imports this module)
