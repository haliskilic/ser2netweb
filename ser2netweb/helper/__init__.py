"""The privileged helper (Linux): a small root service that does for ser2netweb the few
things that need CAP_NET_ADMIN, which ser2netweb itself never has: setting a CAN
interface's bit timing and modes, restarting it after bus-off, dropping its transmit queue
(down + up), blinking its LED, raising the receive buffer of ser2netweb's CAN socket, and
lending a USB adapter over USB/IP (binding it to usbip-host and handing the client's
connection to the kernel; this needs the sysfs drop-in packaging/can/helper-usbip.conf).

It is off by default. The packages and packaging/systemd/ install ser2netweb-helper.service without
enabling it; `sudo systemctl enable --now ser2netweb-helper` starts it now and at boot.
Without it ser2netweb only reads an interface's settings (set them with systemd-networkd,
packaging/can/80-can.network, or `ip link`). Run it as: `ser2netweb helper` (the standalone
executable, a pip install) or `python3 -E -s -m ser2netweb.helper` (a source checkout, from
its folder). Standard library only; it imports nothing of ser2netweb but this package,
__init__.py and ser2netweb/can/backend.py (BusSettings).

The socket: SOCKET, a Unix stream socket, 0660, root's and the group ser2netweb's. A peer
is let in when SO_PEERCRED says it is root or the account ser2netweb (`--user`); anyone
else is told so and disconnected. One JSON object per line each way (UTF-8, at most
MAX_LINE bytes), one reply per request, in order:

    {"id": 7, "op": "can.configure", "iface": "can0", "settings": {"bitrate": 500000, ...}}
    {"id": 7, "ok": true}
    {"id": 8, "ok": false, "error": "not_permitted", "detail": "<an English sentence>"}

`error` is one of ERRORS. The ops (ser2netweb/helper/daemon.py, one function each):

    ping           -> {"version", "protocol", "ops"}
    can.configure  iface, settings (the fields of ser2netweb.can.backend.BusSettings, all of
                   them): the link down, `ip link set ... type can ...`, up again
    can.restart    iface: leaves bus-off now (nothing to do when it isn't bus-off)
    can.flush      iface: down + up, which drops what the adapter has not sent yet
    can.identify   iface, seconds (1..60): `ethtool --identify` blinks the adapter's LED
    can.rcvbuf     size, with ser2netweb's own CAN socket passed along (SCM_RIGHTS):
                   SO_RCVBUFFORCE on it -> {"size": what the socket now has}

For lending a USB adapter to one developer PC over USB/IP (ser2netweb/helper/usb.py says
how; ser2netweb does the USB/IP handshake and the leases, the kernel's usbip-host the USB
traffic):

    usb.status     -> {"usbip_host": loaded?, "devices": [the allow-listed USB devices: bus
                   id, vid, pid, serial, driver, usbip_status, interfaces with their network
                   interfaces, the USB/IP device record, "export"], "ended": [...],
                   "allow_problem": what is wrong with the allow-list, or ""}
    usb.export     busid, vid, pid, serial (checked against the device), peer (the
                   client's address: the connection must come from it), seconds (when it
                   is given back at the latest), lease, bus, user, name (noted with it),
                   with the client's connected TCP socket passed along (SCM_RIGHTS): the
                   device to usbip-host, the socket to the kernel -> {"device": record}
    usb.release    busid[, lease]: the device back to its own driver
    usb.renew      busid, lease, seconds: a new end for an export

The helper gives a device back by itself when its time is over, the client went away or
the device was unplugged, and at its start for what an earlier run left lent out.

The allow-list: ALLOW_FILE, written by the admin (the helper never writes it), owned by
root and writable by nobody else; a missing, unreadable or malformed one allows nothing.
Each "can" entry names an interface, a USB serial number, or both (then both must
match), so an adapter can be allowed whatever name it gets; each "usb" entry a USB device
that may be lent out over USB/IP, "VID:PID" or "VID:PID:serial" (hex, as lsusb shows):

    {"can": [{"interface": "can0"}, {"usb_serial": "012345"},
             {"interface": "can1", "usb_serial": "067890"}],
     "usb": ["0bfd:0117:012345"],
     "max_rcvbuf": 8388608}

`max_rcvbuf` (bytes, default DEFAULT_RCVBUF_MAX) caps can.rcvbuf. The file is read again
for every request: a change applies without a restart. Every request is logged (stdout:
the journal) with the peer's pid and uid.
"""

import os

SOCKET = "/run/ser2netweb/helper.sock"
# the longest path a Unix socket can have, in bytes (Linux: sun_path's 108 with its NUL)
UNIX_PATH_MAX = 107
ALLOW_FILE = "/etc/ser2netweb/helper.json"
PROTOCOL = 1
MAX_LINE = 65536
DEFAULT_RCVBUF_MAX = 8 * 1024 * 1024
RCVBUF_LIMIT = 256 * 1024 * 1024  # what an allow-list may raise max_rcvbuf to
ERRORS = ("invalid", "not_permitted", "not_found", "not_supported", "busy", "failed",
          "unknown_op")
RESERVED_OPS: tuple[str, ...] = ()  # ops a later release will have (refused as not supported)


def socket_path_problem(path: str) -> str:
    """Why `path` can't be a Unix socket's ("" when it can): longer than UNIX_PATH_MAX
    bytes, which bind() and connect() refuse with an OSError that has no errno."""
    size = len(os.fsencode(path))
    if size <= UNIX_PATH_MAX:
        return ""
    return (f"the path is {size} bytes long, and a Unix (AF_UNIX) socket's path has at most "
            f"{UNIX_PATH_MAX}")
