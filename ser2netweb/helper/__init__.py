"""The privileged helper (Linux): a small root service that does for ser2netweb the few
things that need CAP_NET_ADMIN, which ser2netweb itself never has: setting a CAN
interface's bit timing and modes, restarting it after bus-off, dropping its transmit queue
(down + up), blinking its LED, and raising the receive buffer of ser2netweb's CAN socket.

It is off by default. The packages and systemd/ install ser2netweb-helper.service without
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

Reserved, for lending a USB adapter over USB/IP (not in this release; each will be one more
op function): usb.export (a connected TCP socket passed along and a USB device: bound to
usbip-host, the socket handed to the kernel), usb.release (the device back to its own
driver), usb.status. A request for one is refused as not supported yet.

The allow-list: ALLOW_FILE, written by the admin (the helper never writes it), owned by
root and writable by nobody else; a missing, unreadable or malformed one allows nothing.
Each entry names an interface, a USB serial number, or both (then both must match), so
an adapter can be allowed whatever name it gets:

    {"can": [{"interface": "can0"}, {"usb_serial": "012345"},
             {"interface": "can1", "usb_serial": "067890"}],
     "max_rcvbuf": 8388608}

`max_rcvbuf` (bytes, default DEFAULT_RCVBUF_MAX) caps can.rcvbuf. The file is read again
for every request: a change applies without a restart. Every request is logged (stdout:
the journal) with the peer's pid and uid.
"""

SOCKET = "/run/ser2netweb/helper.sock"
ALLOW_FILE = "/etc/ser2netweb/helper.json"
PROTOCOL = 1
MAX_LINE = 65536
DEFAULT_RCVBUF_MAX = 8 * 1024 * 1024
RCVBUF_LIMIT = 256 * 1024 * 1024  # what an allow-list may raise max_rcvbuf to
ERRORS = ("invalid", "not_permitted", "not_found", "not_supported", "busy", "failed",
          "unknown_op")
RESERVED_OPS = ("usb.export", "usb.release", "usb.status")
