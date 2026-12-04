"""The client of the privileged helper (ser2netweb/helper/: a root service, Linux, off by
default): what the SocketCAN backend asks of it when ser2netweb itself may not change a
CAN interface (no CAP_NET_ADMIN).

    client = helperclient.get()      # None: no helper installed or running (asked again
    if client is not None:           # after CACHE_SECONDS)
        client.configure("can0", settings)

Every call is one connection and one request, at most TIMEOUT seconds. A refusal raises
HelperError, an English sentence; the subclasses are also the backend's errors:
HelperNotPermitted (NotPermitted: not on the helper's allow-list), HelperAdapterMissing
(AdapterMissing), HelperNotSupported (NotSupported). Standard library only.
"""
from __future__ import annotations

import dataclasses
import json
import socket
import sys
import threading
import time
from typing import Any, Optional

from .. import envvars
from ..helper import MAX_LINE, SOCKET, socket_path_problem
from .backend import AdapterMissing, BackendError, BusSettings, NotPermitted, NotSupported

SOCKET_ENV = "SER2NETWEB_HELPER_SOCKET"  # another socket (tests, a second helper)
TIMEOUT = 5.0          # one request: a USB adapter's down + up takes well under a second
USB_TIMEOUT = 20.0     # usb.export / usb.release: unbind, bind, waits for the kernel
CACHE_SECONDS = 5.0    # how long get()'s answer holds


class HelperError(BackendError):
    """The helper is not there, or did not do what was asked (str(e): why)."""


class HelperNotPermitted(HelperError, NotPermitted):
    """The helper refused: the interface is not on its allow-list, or this account may not
    use it."""


class HelperAdapterMissing(HelperError, AdapterMissing):
    """No such interface."""


class HelperNotSupported(HelperError, NotSupported):
    """The adapter, its driver or the helper can't do that."""


_ERRORS: dict[str, type[HelperError]] = {"not_permitted": HelperNotPermitted,
                                         "not_found": HelperAdapterMissing,
                                         "not_supported": HelperNotSupported}


def socket_path() -> str:
    return envvars.text(SOCKET_ENV) or SOCKET


def settings_dict(settings: BusSettings) -> dict[str, Any]:
    """The BusSettings fields of `settings` (also of a subclass: only these)."""
    return {f.name: getattr(settings, f.name) for f in dataclasses.fields(BusSettings)}


class HelperClient:
    def __init__(self, path: str = "", timeout: float = TIMEOUT):
        self.path = path or socket_path()
        self.timeout = timeout
        self._ids = 0

    def call(self, op: str, fds: tuple[int, ...] = (), **args: Any) -> dict[str, Any]:
        """One request; its reply's fields. Raises HelperError."""
        if not sys.platform.startswith("linux"):
            raise HelperNotSupported("The ser2netweb helper is a Linux service.")
        if why := socket_path_problem(self.path):
            raise HelperError(f"The ser2netweb helper can't be reached at {self.path}: {why} "
                              f"(set {SOCKET_ENV} to a shorter one).")
        self._ids += 1
        line = json.dumps({"id": self._ids, "op": op, **args}).encode() + b"\n"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            try:
                s.connect(self.path)
            except OSError as e:
                raise HelperError(f"The ser2netweb helper is not reachable at {self.path}: "
                                  f"{e.strerror or e}.") from None
            try:
                try:
                    sent = socket.send_fds(s, [line], list(fds)) if fds else 0
                    if sent < len(line):  # (nothing more to send: the helper may have
                        s.sendall(line[sent:])  # answered and closed, b"" would be EPIPE)
                except (BrokenPipeError, ConnectionResetError):
                    pass   # (a helper that refuses this peer answers and closes at once:
                    #        its answer is still there to read)
                buf = b""
                while b"\n" not in buf:
                    if len(buf) > MAX_LINE:
                        raise HelperError("The ser2netweb helper's answer is too long.")
                    chunk = s.recv(65536)
                    if not chunk:
                        raise HelperError("The ser2netweb helper closed the connection "
                                          "without an answer.")
                    buf += chunk
            except TimeoutError:
                raise HelperError(f"The ser2netweb helper did not answer {op} within "
                                  f"{self.timeout:g} s.") from None
            except OSError as e:
                raise HelperError(f"The ser2netweb helper's connection failed: "
                                  f"{e.strerror or e}.") from None
        finally:
            s.close()
        try:
            reply = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            reply = None
        if not isinstance(reply, dict):
            raise HelperError("The ser2netweb helper's answer is not JSON.")
        if reply.get("ok") is not True:
            detail = str(reply.get("detail") or "The ser2netweb helper refused it.")
            raise _ERRORS.get(str(reply.get("error")), HelperError)(detail)
        return reply

    def ping(self) -> dict[str, Any]:
        """{"version", "protocol", "ops"} of the helper."""
        return self.call("ping")

    def configure(self, iface: str, settings: BusSettings) -> None:
        """The interface down, these bit timings and modes, up again."""
        self.call("can.configure", iface=iface, settings=settings_dict(settings))

    def restart(self, iface: str) -> None:
        """Out of bus-off now (nothing happens when it isn't bus-off)."""
        self.call("can.restart", iface=iface)

    def flush(self, iface: str) -> None:
        """Down + up: drops the frames the adapter has not sent."""
        self.call("can.flush", iface=iface)

    def identify(self, iface: str, seconds: int) -> None:
        """Blinks the adapter's LED for `seconds` (1..60), if it has one (ethtool)."""
        self.call("can.identify", iface=iface, seconds=int(seconds))

    def raise_rcvbuf(self, sock: socket.socket, size: int) -> int:
        """SO_RCVBUFFORCE on our own socket (passed to the helper); the size it now has
        (the kernel's, which counts its overhead: about twice `size`)."""
        reply = self.call("can.rcvbuf", fds=(sock.fileno(),), size=int(size))
        got = reply.get("size")
        if not isinstance(got, int):
            raise HelperError("The ser2netweb helper's answer has no size.")
        return got

    # --- lending a USB adapter over USB/IP (ser2netweb/helper/usb.py) -------------------
    def _usb(self) -> HelperClient:
        return HelperClient(self.path, max(self.timeout, USB_TIMEOUT))

    def usb_status(self) -> dict[str, Any]:
        """{"usbip_host", "devices", "ended", "now"}: the allow-listed USB devices."""
        return self.call("usb.status")

    def usb_export(self, sock: socket.socket, *, busid: str, vid: str, pid: str, serial: str,
                   peer: str, seconds: int, lease: str = "", bus: str = "", user: str = "",
                   name: str = "") -> dict[str, Any]:
        """The device to usbip-host and the client's connection `sock` to the kernel's stub;
        {"device": its USB/IP device record, "driver": the driver it had}."""
        return self._usb().call("usb.export", fds=(sock.fileno(),), busid=busid, vid=vid,
                                pid=pid, serial=serial, peer=peer, seconds=int(seconds),
                                lease=lease, bus=bus, user=user, name=name)

    def usb_release(self, busid: str, lease: str = "") -> dict[str, Any]:
        """The device back to its own driver: {"released": bool, "driver"}."""
        return self._usb().call("usb.release", busid=busid, lease=lease)

    def usb_renew(self, busid: str, lease: str, seconds: int) -> dict[str, Any]:
        """A new end for an export, `seconds` from now: {"until"}."""
        return self.call("usb.renew", busid=busid, lease=lease, seconds=int(seconds))


_lock = threading.Lock()
_cached: Optional[tuple[float, str, Optional[HelperClient]]] = None


def get() -> Optional[HelperClient]:
    """A client of the helper when one answers on its socket, else None (Linux only).
    The answer is kept CACHE_SECONDS, so a backend may ask before every change."""
    global _cached
    if not sys.platform.startswith("linux"):
        return None
    path = socket_path()
    with _lock:
        if _cached is not None and _cached[1] == path and \
                time.monotonic() - _cached[0] < CACHE_SECONDS:
            return _cached[2]
    client = HelperClient(path)
    found: Optional[HelperClient] = client
    try:
        client.ping()
    except HelperError:
        found = None
    with _lock:
        _cached = (time.monotonic(), path, found)
    return found


def forget() -> None:
    """Ask again at the next get() (after the helper was started, or failed)."""
    global _cached
    with _lock:
        _cached = None
