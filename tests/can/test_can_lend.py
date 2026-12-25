"""Exclusive mode: leases of a CAN bus's USB adapter (ser2netweb/can/lend.py) with the bus's
hub, the REST API and the USB/IP listener, a stand-in for the root helper and for the hub;
the web app is called in this process, the USB/IP listener over real TCP on 127.0.0.1
(the lease's address and others of the loopback):

  * config: the `lend` section's defaults (off, 127.0.0.1:3240, 240 min, a lease needed,
    60 s to attach again), round trip, the edit rules, warnings (loopback, not Linux), its
    listener among the bus's, buses lending on one address and port sharing it (no clash),
    a clash with another address or with a mapping;
  * a lease (POST): 201 with the bus id to attach (the device's and a random part) and the
    command lines (Linux usbip, Windows usbip-win2, --tcp-port when not 3240); the hub
    stops and the bus shows "lent to <user> from <ip> until HH:MM"; the holder asking
    again extends it (also at the helper when attached); somebody else: 409; GET shows the
    lease, the bus id to attach to its holder only;
  * the listener: a device list shows the lease's device under its bus id to the lease's
    address only; an import from another address, with another random part, after the end,
    or a second one while attached is refused (the status the client prints); the right one
    is exported by the helper with the connection, its address, the time left and the
    lease's notes, and the reply carries the record under the bus id asked for;
  * the end: given back (holder; admin; another operator 403), the time over, the client
    gone and not back within reattach_seconds (back in time: attached again), at once for
    reattach_seconds 0 or an unplugged device, lending switched off or the bus deleted; the
    helper gives the device back and the hub starts again; a restart is refused while lent;
    a lease taken with a personal access token ends once Settings switches the accounts'
    tokens off, or revokes, expires (the lease is capped at its expiry) or deletes the
    account of the token that took or last extended it; a web UI lease once its account
    drops below operator, never for the tokens; a change whose save fails ends nothing;
  * refusals of a lease: no such bus, lending off, a simulated bus, not Linux (usbipd-win),
    no helper, usbip-host not loaded, the adapter not on the helper's allow-list, an address
    not allowed, minutes out of range, a device another bus's lease has;
  * the lending's view and the bus's status say why it can't be lent before anybody tries:
    usbip-host not loaded, an interface with no USB device behind it (vcan), python-can's
    virtual bus (from /sys, no helper asked), and what the helper said (no helper, the
    adapter not on its allow-list: asked at most once a minute, again after a refused or a
    given-back lease; the Lend button may try again); a lease is still refused with 409;
  * a restarted ser2netweb takes over what the helper still has lent out (no hub starts);
  * without require_lease an allowed address attaches the device by its own bus id (a
    lease is made for it) and another address is not even answered;
  * the real Linux client (usbip, when installed): `usbip list -r` shows the lease's device,
    `usbip attach` gets past the bus id check (it then fails at the missing vhci driver of
    this test machine), a wrong bus id: "Device not found";
  * nothing runs (no thread) while no bus lends.

Run: python3 tests/can/test_can_lend.py   (binds 127.0.0.1: use the netns runner)
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._server import free_port

from ser2netweb.can import config as can_config
from ser2netweb.can import helperclient as hc
from ser2netweb.can import lend as lend_mod
from ser2netweb.can import usbip
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.lend import LendService
from ser2netweb.config import AppConfig, ConfigError
from ser2netweb.web import auth

PW = "can-lend-pass-1"
ADMIN_TOKEN = "s2n_can-lend-admin-token"
OP_TOKEN = "s2n_can-lend-operator-token"
OP2_TOKEN = "s2n_can-lend-operator2-token"
VIEW_TOKEN = "s2n_can-lend-viewer-token"
# personal access tokens (operator): the account op's PT1 .. PT3 and PTX (it expires 10
# minutes into the lending's clock), op2's PT4
PERSONAL = {"pt1": ("op", 0.0), "pt2": ("op", 0.0), "pt3": ("op", 0.0),
            "ptx": ("op", 1_800_000_600.0), "pt4": ("op2", 0.0)}
CSRF = "can-lend-csrf"


def personal_token(name: str) -> str:
    return f"s2n_can-lend-personal-{name}"


def personal_id(name: str) -> str:
    return f"{list(PERSONAL).index(name) + 0xf1:016x}"
RECORD = {"path": "/sys/devices/pci0000:00/0000:00:14.0/usb1/1-2", "busid": "1-2",
          "busnum": 1, "devnum": 5, "speed": 3, "idVendor": 0x0BFD, "idProduct": 0x0117,
          "bcdDevice": 0x0100, "bDeviceClass": 0, "bDeviceSubClass": 0, "bDeviceProtocol": 0,
          "bConfigurationValue": 1, "bNumConfigurations": 1, "bNumInterfaces": 1,
          "interfaces": [[255, 255, 255]]}
USBIP = "/usr/bin/usbip"


class StubHub:
    made: list[StubHub] = []

    def __init__(self, bus, *, backend_factory, log, audit, data_dir) -> None:
        self.bus, self.calls = bus, ["init"]
        StubHub.made.append(self)

    def start(self) -> None:
        self.calls.append("start")

    def stop(self, timeout: float = 3.0) -> None:
        self.calls.append("stop")

    def update(self, bus) -> bool:
        self.bus = bus
        return True

    def snapshot(self) -> dict:
        return {"id": self.bus.id, "name": self.bus.name, "state": "running"}


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


class FakeHelper:
    """The helper's usb.* ops as ser2netweb sees them (HelperClient's methods)."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.usbip_host = True
        self.devices = {"1-2": {"busid": "1-2", "vid": "0bfd", "pid": "0117", "serial": "012345",
                                "manufacturer": "Kvaser AB", "product": "Kvaser Leaf v3",
                                "driver": "usb", "status": None, "record": RECORD,
                                "interfaces": [{"name": "1-2:1.0", "driver": "kvaser_usb",
                                                "net": ["can0"]}]}}
        self.exports: dict[str, dict] = {}
        self.ended: list[dict] = []
        self.calls: list[tuple] = []
        self.fail: hc.HelperError | None = None
        self.allow_problem = ""

    def usb_status(self) -> dict:
        self.calls.append(("status",))
        if self.fail is not None:
            raise self.fail
        devices = []
        for busid, d in self.devices.items():
            e = self.exports.get(busid)
            view = {k: v for k, v in e.items() if k != "sock"} if e else None
            devices.append(dict(d, export=view, status=2 if e else None))
        return {"usbip_host": self.usbip_host, "devices": devices, "ended": list(self.ended),
                "now": self.clock(), "allow_problem": self.allow_problem}

    def usb_export(self, sock, *, busid, vid, pid, serial, peer, seconds, lease="", bus="",
                   user="", name=""):
        self.calls.append(("export", busid, peer, seconds, lease, bus, user, name))
        if self.fail is not None:
            raise self.fail
        if usbip.client_ip(sock.getpeername()[0]) != peer:
            raise hc.HelperNotPermitted("another address")
        d = self.devices[busid]
        assert (d["vid"], d["pid"], d["serial"]) == (vid, pid, serial)
        assert sock.getblocking(), "handed over blocking, as usbipd hands it"
        # the kernel's reference to the connection
        self.exports[busid] = {"lease": lease, "bus": bus, "user": user, "name": name,
                               "peer": peer, "until": self.clock() + seconds,
                               "since": self.clock(), "driver": "usb",
                               "sock": socket.socket(fileno=os.dup(sock.fileno()))}
        return {"status": 2, "driver": "usb", "device": d["record"]}

    def usb_release(self, busid, lease=""):
        self.calls.append(("release", busid, lease))
        e = self.exports.pop(busid, None)
        if e is not None:
            e["sock"].close()
            self.ended.append({"lease": e["lease"], "busid": busid,
                               "reason": "given back by ser2netweb"})
        return {"released": e is not None, "driver": "usb"}

    def usb_renew(self, busid, lease, seconds):
        self.calls.append(("renew", busid, lease, seconds))
        self.exports[busid]["until"] = self.clock() + seconds
        return {"until": self.exports[busid]["until"]}

    def peer_gone(self, busid: str, reason: str = "client gone") -> None:
        e = self.exports.pop(busid)
        e["sock"].close()
        self.ended.append({"lease": e["lease"], "busid": busid, "reason": reason})

    def close(self) -> None:
        for e in self.exports.values():
            e["sock"].close()


def bus(bid: str = "lab", **lend) -> dict:
    return {"id": bid, "name": bid.upper(), "adapter": {"backend": "socketcan", "channel": "can0"},
            "lend": {"enabled": True, "bind_ip": "127.0.0.1", **lend}}


_PW_HASH: list[str] = []


def pw_hash() -> str:
    """The hash of PW, made once (each takes a while by design)."""
    if not _PW_HASH:
        _PW_HASH.append(auth.hash_password(PW))
    return _PW_HASH[0]


def app_config(*buses: dict) -> dict:
    tokens = [{"id": f"{i:016x}", "name": name, "sha256": auth.hash_token(tok), "role": role}
              for i, (name, tok, role) in enumerate((("ops", OP_TOKEN, "operator"),
                                                     ("ops2", OP2_TOKEN, "operator"),
                                                     ("view", VIEW_TOKEN, "viewer")))]
    return {"users": [{"username": name, "password_hash": pw_hash(),
                       "role": role, "pwd_version": 1}
                      for name, role in (("admin", "admin"), ("op", "operator"),
                                         ("op2", "operator"))],
            "api_token_hash": auth.hash_token(ADMIN_TOKEN), "api_token_role": "admin",
            "api_tokens": tokens, "can_buses": list(buses),
            "personal_tokens": [{"id": personal_id(name), "name": name, "role": "operator",
                                 "sha256": auth.hash_token(personal_token(name)),
                                 "user": user, "expires": expires, "source": "local"}
                                for name, (user, expires) in PERSONAL.items()]}


def fake_sysfs(usbip_host: bool = True) -> str:
    """A /sys with the USB drivers (usbip-host loaded or not), no network interfaces."""
    root = tempfile.mkdtemp(prefix="s2n_lend_sys_")
    os.makedirs(os.path.join(root, "bus", "usb", "drivers", "usb"))
    os.makedirs(os.path.join(root, "class", "net"))
    if usbip_host:
        os.makedirs(os.path.join(root, "bus", "usb", "drivers", "usbip-host"))
    return root


def net_iface(sysfs: str, name: str, usb: bool) -> None:
    """A network interface in a fake /sys: behind a USB device's interface, or virtual."""
    net = os.path.join(sysfs, "class", "net", name)
    os.makedirs(net)
    if usb:
        dev = os.path.join(sysfs, "devices", "pci0000:00", "usb1", "1-2")
        os.makedirs(os.path.join(dev, "1-2:1.0"))
        with open(os.path.join(dev, "idVendor"), "w") as fh:
            fh.write("0bfd\n")
        os.symlink(os.path.join(dev, "1-2:1.0"), os.path.join(net, "device"))


class Lab:
    """The web app in this process, with the stand-ins for the hub, the helper and /sys."""

    def __init__(self, *buses: dict, platform: str = "linux", helper: bool = True,
                 sysfs: str = "") -> None:
        StubHub.made = []
        self.port = free_port()
        cfg = [dict(b, lend=dict(b.get("lend", {}), port=b.get("lend", {}).get(
            "port", self.port))) for b in buses]
        self.app = App(app_config(*cfg))
        self.state = self.app.state
        self.clock = Clock()
        self.helper = FakeHelper(self.clock)
        self.state.can.hub_factory = StubHub
        self.sysfs = sysfs or fake_sysfs()
        self.state.can.lend = LendService(
            self.state.can, helper=(lambda: self.helper) if helper else (lambda: None),
            clock=self.clock, platform=platform,
            usbip_status=lambda busid: 2 if busid in self.helper.exports else None,
            sysfs=self.sysfs)
        self.lend = self.state.can.lend

    def __enter__(self) -> Lab:
        self.run(self.state.can.start_all())
        return self

    def __exit__(self, *exc) -> None:
        self.helper.close()
        self.app.__exit__(*exc)
        shutil.rmtree(self.sysfs, ignore_errors=True)

    def run(self, coro):
        return self.app.loop.run_until_complete(coro)

    def api(self, method: str, path: str, token: str = OP_TOKEN, body=None,
            client: str = "127.0.0.1"):
        st, _h, text = self.app.call(method, f"/api/v1/can/buses/{path}", client=client,
                                     headers={"Authorization": f"Bearer {token}"},
                                     json_body=body)
        return st, (json.loads(text) if text else None)

    def take(self, body=None, token: str = OP_TOKEN, client: str = "127.0.0.1",
             bid: str = "lab"):
        return self.api("POST", f"{bid}/lend", token, body if body is not None else {},
                        client)

    def off_loop(self, fn, *args):
        """A client call while the event loop runs (the listener may need it)."""
        return self.run(asyncio.to_thread(fn, *args))

    def audit(self) -> list[str]:
        return [r.get("action", "") for r in self.state.read_audit()]

    def sign_in(self, user: str) -> str:
        """A web UI session of `user`: the Cookie header of its requests."""
        from tests._asgi import cookies
        st, h, _ = self.app.call("POST", "/login", fields={"username": user, "password": PW,
                                                           "_csrf": CSRF},
                                 headers={"Cookie": f"ser2net_csrf={CSRF}"})
        assert st == 303, st
        return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"

    def settings(self, session: str, path: str, **fields) -> int:
        """A Settings form as the page posts it: its status (303 done, 400 refused)."""
        st, _h, _text = self.app.call("POST", f"/settings/{path}",
                                      fields={**fields, "_csrf": CSRF},
                                      headers={"Cookie": session})
        return st

    def ui(self, session: str, method: str, bid: str = "lab"):
        """The bus page's Lend / Give back (/api/can/buses/<id>/lend)."""
        st, _h, text = self.app.call(method, f"/api/can/buses/{bid}/lend",
                                     headers={"Cookie": session, "X-CSRF-Token": CSRF},
                                     json_body={})
        return st, (json.loads(text) if text else None)


def devlist(port: int, source: str = "127.0.0.1") -> list[tuple[str, int, int]]:
    with socket.socket() as c:
        c.bind((source, 0))
        c.settimeout(10)
        c.connect(("127.0.0.1", port))
        c.sendall(struct.pack(">HHI", 0x0111, 0x8005, 0))
        head = usbip.recv_exact(c, 12)
        assert head[:8] == b"\x01\x11\x00\x05\0\0\0\0", head.hex()
        out = []
        for _ in range(struct.unpack(">I", head[8:])[0]):
            rec = usbip.unpack_device(usbip.recv_exact(c, 312))
            usbip.recv_exact(c, 4 * rec["bNumInterfaces"])
            out.append((rec["busid"], rec["idVendor"], rec["idProduct"]))
        return out


class Attached:
    """An import: the reply's status and record; the client's socket stays open."""

    def __init__(self, port: int, busid: str, source: str = "127.0.0.1") -> None:
        self.sock = socket.socket()
        self.sock.bind((source, 0))
        self.sock.settimeout(10)
        self.sock.connect(("127.0.0.1", port))
        self.sock.sendall(struct.pack(">HHI", 0x0111, 0x8003, 0) + busid.encode().ljust(32, b"\0"))
        head = usbip.recv_exact(self.sock, 8)
        self.status = struct.unpack(">HHI", head)[2]
        self.record = usbip.unpack_device(usbip.recv_exact(self.sock, 312)) \
            if self.status == 0 else None

    def close(self) -> None:
        self.sock.close()


def attach(lab: Lab, busid: str, source: str = "127.0.0.1") -> Attached:
    a: Attached = lab.off_loop(Attached, lab.port, busid, source)
    return a


# --------------------------------------------------------------------------------------
def test_config():
    b = CanBusConfig.from_dict({"id": "x", "name": "X"})
    assert b.lend == can_config.CanLend() and (b.lend.enabled, b.lend.bind_ip, b.lend.port,
                                               b.lend.max_minutes, b.lend.require_lease,
                                               b.lend.reattach_seconds) == (
        False, "127.0.0.1", 3240, 240, True, 60), b.lend
    assert b.listeners() == []
    d = bus("x", allowed_client_ips=["10.0.0.0/24"], port=3241)
    b = CanBusConfig.from_dict(d)
    assert not b.input_notes and b.listeners() == [("tcp", "127.0.0.1", 3241, "usbip")]
    assert CanBusConfig.from_dict(b.to_dict()).to_dict() == b.to_dict()
    b.validate_input()
    noted = CanBusConfig.from_dict({**d, "lend": {**d["lend"], "require_lease": "off",
                                                  "colour": 1}})
    kinds = {n.path: n.kind for n in noted.input_notes}
    assert kinds == {"lend.require_lease": "switch_text", "lend.colour": "unknown"}, kinds
    assert noted.lend.require_lease is True, "a protective switch: text keeps it on"
    for over, want in (({"port": 0}, "between 1 and 65535"),
                       ({"bind_ip": "10.0.0.300"}, "bind IP"),
                       ({"allowed_client_ips": ["lab-pc"]}, "Not an IP address"),
                       ({"max_minutes": 0}, "lend.max_minutes"),
                       ({"max_minutes": 1441}, "lend.max_minutes"),
                       ({"reattach_seconds": -1}, "lend.reattach_seconds"),
                       ({"require_lease": False, "allowed_client_ips": []},
                        "lend.allowed_client_ips"),
                       ({"enabled": "yes"}, "lend.enabled")):
        try:
            CanBusConfig.from_dict({**d, "lend": {**d["lend"], **over}}).validate_input()
            raise AssertionError(f"accepted {over}")
        except ConfigError as e:
            assert want in str(e), (over, e)
    try:
        CanBusConfig.from_dict({**d, "adapter": {"backend": "sim", "channel": "sim0"}}
                               ).validate_input()
        raise AssertionError("a simulated bus lends")
    except ConfigError as e:
        assert "simulated bus has no USB adapter" in str(e), e
    CanBusConfig.from_dict({**d, "lend": {**d["lend"], "require_lease": False,
                                          "allowed_client_ips": ["10.0.0.5"]}}).validate_input()
    real_sys = can_config.sys
    # (on Linux, where lending works, the address is looked at; elsewhere "not Linux" first)
    can_config.sys = types.SimpleNamespace(platform="linux")   # type: ignore[assignment]
    try:
        warn = CanBusConfig.from_dict(d).input_warnings()
        assert any("loopback" in w for w in warn), warn
        assert not any("loopback" in w for w in CanBusConfig.from_dict(
            {**d, "lend": {**d["lend"], "bind_ip": "0.0.0.0"}}).input_warnings())
        can_config.sys = types.SimpleNamespace(platform="win32")   # type: ignore[assignment]
        warn = CanBusConfig.from_dict(d).input_warnings()
        assert any("usbipd-win" in w for w in warn) and not any("loopback" in w for w in warn)
    finally:
        can_config.sys = real_sys
    # two buses on one address and port share the listener; another address of it clashes
    two = AppConfig.from_dict({"can_buses": [bus("a", port=3240), bus("b", port=3240)]})
    assert two._can_clashes() == [], two._can_clashes()
    other = AppConfig.from_dict({"can_buses": [bus("a", bind_ip="0.0.0.0", port=3240),
                                               bus("b", port=3240)]})
    assert [str(e) for _k, e, _i in other._can_clashes()] == [
        "CAN buses 'A' and 'B' both use TCP port 3240 on overlapping addresses (0.0.0.0 / "
        "127.0.0.1)."], other._can_clashes()
    mapped = AppConfig.from_dict({"can_buses": [bus("a", port=4555)], "mappings": [
        {"id": "m1", "name": "m", "serial": {"port": "/dev/ttyUSB0"},
         "network": {"port": 4555, "bind_ip": "127.0.0.1"}}]})
    assert any("usbip service" in str(e) for _k, e, _i in mapped._can_clashes()), \
        mapped._can_clashes()
    print("config: lend defaults, round trip, notes, edit rules, warnings (loopback, not "
          "Linux), one listener for buses on one address and port, clashes  OK")


def test_lease_and_attach():
    with Lab(bus()) as lab:
        st = lab.state
        first = StubHub.made[0]
        assert st.can.hub("lab") is first and "start" in first.calls
        assert lab.lend.servers, "listening"
        status, got = lab.take({"minutes": 30})
        assert status == 201 and got["created"] is True, (status, got)
        lease = got["lease"]
        name = lease["attach_busid"]
        assert re.fullmatch(r"1-2\.[a-hjkmnp-z2-9]{12}", name), name   # (no 0 o 1 l i)
        assert lease["user"] == "api-token:ops" and lease["client"] == "127.0.0.1" and \
            lease["state"] == "reserved" and lease["until"] == lab.clock.t + 1800, lease
        cmds = got["commands"]
        assert cmds["linux"] == ["sudo modprobe vhci-hcd",
                                 f"sudo usbip --tcp-port {lab.port} attach -r 127.0.0.1 -b {name}"]
        assert cmds["windows"] == [f'& "C:\\Program Files\\USBip\\usbip.exe" --tcp-port '
                                   f"{lab.port} attach -r 127.0.0.1 -b {name}"], cmds
        assert lend_mod.commands(lend_mod.Lease(**{k: lease[k] for k in ("id", "user",
                                                                          "client")},
                                                bus="lab", name=name, busid="1-2", vid="",
                                                pid="", serial=""), "h", 3240)[
            "linux"][1] == f"sudo usbip attach -r h -b {name}", "no --tcp-port for 3240"
        # the hub stopped; the bus shows who has it
        assert "stop" in first.calls and st.can.hub("lab") is None
        snap = st.can.status("lab")
        until = lend_mod.clock_text(lab.clock.t + 1800)
        text = f"lent to api-token:ops from 127.0.0.1 until {until}"
        assert snap["state"] == "lent" and snap["lend"]["text"] == text, snap
        assert "attach_busid" not in snap["lend"]["lease"], "the status has no secret"
        # GET: the holder sees the bus id to attach, a viewer token does not
        status, view = lab.api("GET", "lab/lend", VIEW_TOKEN)
        assert status == 200 and view["lease"]["text"] == text and \
            "attach_busid" not in view["lease"] and view["available"] is False, view
        assert lab.api("GET", "lab/lend")[1]["lease"]["attach_busid"] == name
        # somebody else: 409; the holder again: extended
        status, err = lab.take({}, ADMIN_TOKEN)
        assert status == 409 and "lent to api-token:ops" in err["detail"], err
        lab.clock.t += 60
        status, again = lab.take({"minutes": 45})
        assert status == 200 and again["created"] is False and \
            again["lease"]["until"] == lab.clock.t + 2700 and \
            again["lease"]["attach_busid"] == name, again
        # the listener: only the lease's address sees it, only the right bus id attaches
        assert lab.off_loop(devlist, lab.port) == [(name, 0x0BFD, 0x0117)]
        assert lab.off_loop(devlist, lab.port, "127.0.0.2") == []
        for busid, source in ((name, "127.0.0.2"), ("1-2.aaaaaaaaaaaa", "127.0.0.1"),
                              ("1-2", "127.0.0.1")):
            a = attach(lab, busid, source)
            assert a.status == usbip.ST_NODEV, (busid, source, a.status)
            a.close()
        assert not [c for c in lab.helper.calls if c[0] == "export"]
        a = attach(lab, name)
        try:
            assert a.status == 0 and a.record["busid"] == name and \
                a.record["devnum"] == 5, a.record
            (call,) = [c for c in lab.helper.calls if c[0] == "export"]
            assert call == ("export", "1-2", "127.0.0.1", 2700, lease["id"], "lab",
                            "api-token:ops", name), call
            assert lab.lend.lease("lab").state == "attached"
            busy = attach(lab, name)
            assert busy.status == usbip.ST_DEV_BUSY, busy.status
            busy.close()
            assert lab.off_loop(devlist, lab.port) == [], "attached: not listed"
            # while it stays attached the helper is not asked (its requests are logged)
            before = len([c for c in lab.helper.calls if c[0] == "status"])
            lab.clock.t += 10
            lab.run(lab.lend.tick())
            assert len([c for c in lab.helper.calls if c[0] == "status"]) == before
            assert lab.lend.lease("lab").state == "attached"
            # extended while attached: the helper's end moves too
            assert lab.take({"minutes": 50})[0] == 200
            assert ("renew", "1-2", lease["id"], 3000) in lab.helper.calls
            # the client goes away: detached, attaches again within reattach_seconds
            lab.helper.peer_gone("1-2")
            lab.clock.t += 5
            lab.run(lab.lend.tick())
            assert lab.lend.lease("lab").state == "detached"
            assert lab.off_loop(devlist, lab.port) == [(name, 0x0BFD, 0x0117)]
        finally:
            a.close()
        b = attach(lab, name)
        assert b.status == 0 and lab.lend.lease("lab").state == "attached"
        assert lab.lend.lease("lab").attaches == 2
        b.close()
        # gone again, and not back in time: the lease ends, the hub starts again
        lab.helper.peer_gone("1-2")
        lab.clock.t += 5
        lab.run(lab.lend.tick())
        lab.clock.t += 61
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab") is None
        assert ("release", "1-2", lease["id"]) in lab.helper.calls
        assert len(StubHub.made) == 2 and StubHub.made[1].calls == ["init", "start"]
        assert st.can.status("lab")["state"] == "running" and \
            st.can.status("lab")["lend"]["lent"] is False
        assert lab.api("DELETE", "lab/lend")[1] == {"changed": False, "ended": None}
        actions = lab.audit()
        for want in ("api_can_lend_take", "can_lend_attach", "can_lend_detach",
                     "can_lend_end"):
            assert want in actions, (want, actions)
        ends = [r for r in st.read_audit() if r.get("action") == "can_lend_end"]
        assert all(" by " + str(r.get("user")) not in str(r.get("detail", "")) for r in ends), \
            ends   # (the record's user is the holder: not named twice)
    print("a lease: 201 with the bus id and the command lines; the hub stops, the bus is "
          "lent; GET; 409 for others, the holder extends (the helper too); the listener "
          "lists and attaches for the lease's address and bus id only, busy while attached; "
          "detached and attached again; not back in time: ended, given back, the hub "
          "starts  OK")


def test_clock_set():
    """The system clock is set while an adapter is lent: the lease lasts as long as before."""
    with Lab(bus()) as lab:
        steady = [5000.0]
        lab.lend.steady = lambda: steady[0]
        lab.lend._ahead = lab.clock.t - steady[0]

        def passes(seconds):
            lab.clock.t += seconds
            steady[0] += seconds
        assert lab.take({"minutes": 60})[0] == 201
        for step in (7200, -30 * 86400):
            lab.clock.t += step
            until = lab.lend.lease("lab").until
            lab.run(lab.lend.tick())
            lease = lab.lend.lease("lab")
            assert lease is not None and lease.until == until + step, step
        passes(3590)
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab") is not None
        passes(20)
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab") is None, "over after its 60 minutes"
        schemas = lab.app.call("GET", "/api/v1/openapi.json", headers={
            "Authorization": f"Bearer {OP_TOKEN}"})[2]
        schemas = json.loads(schemas)["components"]["schemas"]
        assert "bind_ip" in schemas["CanLend"]["properties"], "the bus's lend settings"
        assert "lease" in schemas["CanLendState"]["properties"], "the lending now"
    print("a lease lasts its minutes also when the system clock is set  OK")


def test_ends():
    with Lab(bus(), bus("lab2", reattach_seconds=0)) as lab:
        st = lab.state
        lab.helper.devices["1-3"] = dict(lab.helper.devices["1-2"], busid="1-3",
                                         serial="067890", record=dict(RECORD, busid="1-3"),
                                         interfaces=[{"name": "1-3:1.0", "net": ["can1"]}])
        st.config.get_can_bus("lab2").adapter.channel = "can1"
        # given back: another operator can't, an admin can
        assert lab.take()[0] == 201
        status, err = lab.api("DELETE", "lab/lend", OP2_TOKEN)
        assert status == 403 and "only they or an admin" in err["detail"], err
        status, got = lab.api("DELETE", "lab/lend", ADMIN_TOKEN)
        assert status == 200 and got["changed"] is True and got["ended"]["user"] == \
            "api-token:ops", got
        assert "api_can_lend_return" in lab.audit()
        assert st.can.hub("lab") is not None, "the hub runs again"
        assert not [c for c in lab.helper.calls if c[0] == "release"], \
            "never attached: nothing to give back"
        # the time is over
        status, got = lab.take({"minutes": 1})
        a = attach(lab, got["lease"]["attach_busid"])
        assert a.status == 0
        lab.clock.t += 61
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab") is None and "1-2" not in lab.helper.exports
        assert st.can.hub("lab") is not None
        a.close()
        # reattach_seconds 0: the first time the client goes away ends it
        status, got = lab.take(bid="lab2")
        assert status == 201 and got["lease"]["device"]["busid"] == "1-3", got
        a = attach(lab, got["lease"]["attach_busid"])
        assert a.status == 0
        lab.helper.peer_gone("1-3")
        lab.clock.t += 5
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab2") is None and st.can.hub("lab2") is not None
        a.close()
        # unplugged: at once, whatever reattach_seconds says
        status, got = lab.take()
        a = attach(lab, got["lease"]["attach_busid"])
        lab.helper.peer_gone("1-2", "unplugged")
        lab.clock.t += 5
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab") is None
        a.close()
        # a restart is refused while lent; lending switched off ends the lease
        assert lab.take()[0] == 201
        assert lab.run(st.can.restart("lab")) == "the CAN bus's adapter is lent out"
        st.config.get_can_bus("lab").lend.enabled = False
        lab.run(st.can.apply(st.config.can_buses))
        assert lab.lend.lease("lab") is None and st.can.hub("lab") is not None
        assert list(lab.lend.servers) == [("127.0.0.1", lab.port)], "lab2 lends there still"
        st.config.get_can_bus("lab").lend.enabled = True
        lab.run(st.can.apply(st.config.can_buses))
        # the bus deleted while lent
        assert lab.take()[0] == 201
        st.config.can_buses[:] = [b for b in st.config.can_buses if b.id != "lab"]
        lab.run(st.can.apply(st.config.can_buses))
        assert lab.lend.lease("lab") is None and st.can.hub("lab") is None
        assert lab.api("POST", "lab/lend", body={})[0] == 404
    print("the end: given back (holder or admin, 403 for others), the time over, the client "
          "gone with reattach_seconds 0, unplugged, lending off, the bus deleted; the hub "
          "starts again; no restart while lent  OK")


def test_ends_with_its_holder():
    from ser2netweb.config import ConfigWriteError

    with Lab(bus()) as lab:
        st = lab.state
        admin, op = lab.sign_in("admin"), lab.sign_in("op")

        def ended(why: str, attached: bool = True) -> None:
            lab.run(lab.lend.tick())
            assert lab.lend.lease("lab") is None and st.can.hub("lab") is not None
            if attached:
                assert ("release", "1-2") in [c[:2] for c in lab.helper.calls] and \
                    "1-2" not in lab.helper.exports, "the helper gave the device back"
            last = next(r for r in st.read_audit() if r.get("action") == "can_lend_end")
            assert why in last.get("detail", ""), (why, last)
            lab.helper.calls.clear()

        def goes_on(what: str) -> None:
            lab.run(lab.lend.tick())
            assert lab.lend.lease("lab") is not None, what

        def take(name: str) -> dict:
            status, got = lab.take({}, personal_token(name))
            assert status in (200, 201), (status, got)
            return got

        # switched off through Settings: an attached lease taken with a personal token ends
        # (the token named in the record), a web UI lease is left alone
        got = take("pt1")
        a = attach(lab, got["lease"]["attach_busid"])
        assert a.status == 0
        goes_on("the token works: the lease goes on")
        assert lab.settings(admin, "access-tokens/enabled") == 303
        ended("op (token:pt1): personal access tokens were switched off")
        a.close()
        assert lab.ui(op, "POST")[0] == 201
        goes_on("a web UI lease is no token's")
        assert lab.ui(op, "DELETE")[0] == 200
        assert lab.settings(admin, "access-tokens/enabled", personal_tokens_enabled="on") == 303
        # the switch's save fails (the lending looks at its leases meanwhile): rolled back,
        # nothing ended
        take("pt1")

        async def failing(*, backup: bool = True) -> bool:
            await lab.lend.tick()   # (the once-a-second look, while the change is unsaved)
            raise ConfigWriteError("config.json could not be written (test)")

        st.asave = failing
        try:
            assert lab.settings(admin, "access-tokens/enabled") == 400
        finally:
            del st.asave
        assert st.config.personal_tokens_enabled is True
        goes_on("a change that was rolled back ends nothing")
        assert lab.take({}, personal_token("pt1"))[0] == 200, "still the holder's"
        # extended with another token, then in the web UI: held by what extended it last
        status, got = lab.take({"minutes": 50}, personal_token("pt2"))
        assert status == 200 and lab.lend.lease("lab").token_label == "op (token:pt2)", got
        assert lab.settings(admin, "access-tokens/revoke", id=personal_id("pt1")) == 303
        goes_on("pt1 no longer holds it")
        assert lab.ui(op, "POST")[0] == 200
        assert lab.settings(admin, "access-tokens/revoke", id=personal_id("pt2")) == 303
        goes_on("the web UI holds it now")
        assert lab.ui(op, "DELETE")[0] == 200
        # revoked while attached
        got = take("pt3")
        a = attach(lab, got["lease"]["attach_busid"])
        assert a.status == 0
        assert lab.settings(admin, "access-tokens/revoke", id=personal_id("pt3")) == 303
        ended("op (token:pt3): the token was revoked")
        a.close()
        # a token that expires before the lease would: the lease ends with it
        got = take("ptx")
        assert got["lease"]["until"] == PERSONAL["ptx"][1], "capped at the token's expiry"
        lab.clock.t = PERSONAL["ptx"][1] + 1
        ended("op (token:ptx): the token expired", attached=False)
        # the token's account deleted
        take("pt4")
        assert lab.settings(admin, "users/delete", username="op2") == 303
        ended("op2 (token:pt4): the token's account was deleted", attached=False)
        # a web UI lease whose account drops below operator
        assert lab.ui(op, "POST")[0] == 201
        goes_on("an operator's")
        assert lab.settings(admin, "users/role", username="op", role="viewer") == 303
        ended("op: the account is below operator now", attached=False)
    print("a lease ends with its holder: a personal token switched off, revoked (attached: "
          "the device given back), expired (the lease never runs past it) or its account "
          "deleted, a web UI account below operator; the token that extended it last holds "
          "it, a web UI extension none; a web UI lease is left alone by the switch; a "
          "change whose save fails ends nothing  OK")


def test_end_waits_for_an_extension():
    # the extension of a lease waits for the helper while the token that took it is
    # revoked: the look at the holders waits for the extension, which hands the lease to
    # its own token, so the lease goes on and the extension's 200 holds
    with Lab(bus()) as lab:
        admin = lab.sign_in("admin")
        status, got = lab.take({}, personal_token("pt1"))
        a = attach(lab, got["lease"]["attach_busid"])
        assert status == 201 and a.status == 0
        gate, real = threading.Event(), lab.helper.usb_renew

        def slow(*args, **kw):
            gate.wait(10)
            return real(*args, **kw)

        async def race():
            ext = asyncio.ensure_future(lab.app._call(
                "POST", "/api/v1/can/buses/lab/lend", None,
                {"Authorization": f"Bearer {personal_token('pt2')}"}, "127.0.0.1",
                "127.0.0.1:8080", {"minutes": 40}))
            await asyncio.sleep(0.2)   # (the extension waits for the helper now)
            st, _h, _text = await lab.app._call(
                "POST", "/settings/access-tokens/revoke", {"id": personal_id("pt1"),
                                                           "_csrf": CSRF},
                {"Cookie": admin}, "127.0.0.1", "127.0.0.1:8080")
            assert st == 303, st
            look = asyncio.ensure_future(lab.lend.tick())
            await asyncio.sleep(0.2)
            assert not look.done(), "the look waits for the extension"
            gate.set()
            done = await ext
            await look
            return done

        lab.helper.usb_renew = slow
        try:
            status, _h, text = lab.run(race())
        finally:
            lab.helper.usb_renew = real
            gate.set()
        lease = lab.lend.lease("lab")
        assert status == 200 and json.loads(text)["created"] is False, (status, text)
        assert lease is not None and lease.token_label == "op (token:pt2)", lease
        a.close()
    print("a look at the holders waits for an extension under way: the lease goes on with "
          "the token that extended it  OK")


def test_overlapping_ticks_wait_for_end():
    """A second tick() while an earlier tick is suspended inside manager.end_lend()
    must wait until the hub is started again, not return early because leases is already empty."""
    with Lab(bus()) as lab:
        admin, op = lab.sign_in("admin"), lab.sign_in("op")
        assert lab.ui(op, "POST")[0] == 201
        st = lab.state
        real_end_lend = st.can.end_lend

        async def race() -> None:
            entered = asyncio.Event()
            release = asyncio.Event()

            async def slow_end_lend(bus_id: str) -> None:
                entered.set()
                await release.wait()
                await real_end_lend(bus_id)

            st.can.end_lend = slow_end_lend
            st_code, _h, _text = await lab.app._call(
                "POST", "/settings/users/role",
                {"username": "op", "role": "viewer", "_csrf": CSRF},
                {"Cookie": admin}, "127.0.0.1", "127.0.0.1:8080")
            assert st_code == 303, st_code
            first = asyncio.create_task(lab.lend.tick())
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            assert lab.lend.lease("lab") is None and st.can.hub("lab") is None
            second = asyncio.create_task(lab.lend.tick())
            await asyncio.sleep(0.05)
            assert not second.done(), "second tick() returned before end_lend() restarted the hub"
            release.set()
            await first
            await second
            assert st.can.hub("lab") is not None

        try:
            lab.run(race())
        finally:
            st.can.end_lend = real_end_lend
    print("overlapping tick() calls wait for an in-flight end_lend() to restart the hub  OK")


def test_refusals():
    with Lab(bus(), bus("simbus"), bus("off", enabled=False),
             bus("lab9", allowed_client_ips=["10.0.0.0/8"], max_minutes=30)) as lab:
        st = lab.state
        st.config.get_can_bus("simbus").adapter.backend = "sim"
        assert lab.take(bid="nosuch")[0] == 404
        assert lab.take(bid="simbus")[1]["detail"] == "The simulated bus has no USB adapter."
        assert "Lending is off" in lab.take(bid="off")[1]["detail"]
        status, err = lab.take(bid="lab9")
        assert status == 403 and "lend.allowed_client_ips" in err["detail"], err
        status, err = lab.take({"client": "10.1.2.3", "minutes": 31}, bid="lab9")
        assert status == 400 and "minutes must be 1 to 30" in err["detail"], err
        status, got = lab.take({"client": "10.1.2.3", "minutes": 30}, bid="lab9")
        assert status == 201 and got["lease"]["client"] == "10.1.2.3", got
        # (lab9's adapter is the same device: no second lease of it)
        status, err = lab.take()
        assert status == 409 and "(CAN bus lab9)" in err["detail"], err
        assert lab.api("DELETE", "lab9/lend")[0] == 200
        for body, want in (({"minutes": 0}, "minutes must be"), ({"minutes": "5"}, "minutes"),
                           ({"client": "lab-pc"}, "client must be an IP address"),
                           ({"client": 5}, "client must be an IP address")):
            status, err = lab.take(body)
            assert status == 400 and want in err["detail"], (body, err)
        status, _ = lab.api("POST", "lab/lend", VIEW_TOKEN, {})
        assert status == 403, "a viewer token may not take a lease"
        lab.helper.usbip_host = False
        status, err = lab.take()
        assert status == 409 and "modprobe usbip-host" in err["detail"], err
        lab.helper.usbip_host = True
        lab.helper.fail = hc.HelperError("The ser2netweb helper is not reachable at x.")
        assert "not reachable" in lab.take()[1]["detail"]
        lab.helper.fail = None
        st.config.get_can_bus("lab").adapter.channel = "can7"
        status, err = lab.take()
        assert status == 409 and "no USB device behind can7" in err["detail"] and \
            "Kvaser Leaf v3 (0bfd:0117, serial 012345, bus id 1-2)" in err["detail"], err
        lab.helper.allow_problem = "usb[1] is left out"
        assert lab.take()[1]["detail"].endswith("The helper says: usb[1] is left out")
        lab.helper.allow_problem = ""
        st.config.get_can_bus("lab").adapter.match.serial = "012345"
        assert lab.take()[0] == 201, "found by its serial number"
        assert lab.api("DELETE", "lab/lend")[0] == 200
    with Lab(bus(), helper=False) as lab:
        status, err = lab.take()
        assert status == 409 and "needs the ser2netweb helper" in err["detail"], err
    with Lab(bus(), platform="win32") as lab:
        status, err = lab.take()
        assert status == 409 and "usbipd-win" in err["detail"], err
        assert not lab.lend.servers, "no listener off Linux"
        assert lab.api("GET", "lab/lend")[1]["problem"] == lend_mod.WINDOWS_ROUTE
    print("refused: no such bus, simulated, off, an address not allowed, minutes out of "
          "range, bad body, a viewer token, no usbip-host, the helper failing, no such "
          "device (the allow-listed ones named), no helper, not Linux  OK")


def test_status_says_why():
    with Lab(bus(), dict(bus("vc"), adapter={"backend": "socketcan", "channel": "vcan0"}),
             dict(bus("pv"), adapter={"backend": "pythoncan",
                                      "pythoncan": {"interface": "virtual"}})) as lab:
        net_iface(lab.sysfs, "can0", usb=True)
        net_iface(lab.sysfs, "vcan0", usb=False)
        start = len(lab.helper.calls)   # (the start's: what is lent out still)

        def asked() -> int:
            return len([c for c in lab.helper.calls[start:] if c[0] == "status"])

        def view(bid: str = "lab") -> dict:
            status, got = lab.api("GET", f"{bid}/lend", VIEW_TOKEN)
            assert status == 200, got
            return got

        got = view()
        assert got["available"] is True and got["problem"] == "" and not got["retry"], got
        assert asked() == 1 and lab.state.can.status("lab")["lend"]["problem"] == ""
        view()
        assert asked() == 1, "the helper's word holds a while (its requests are logged)"
        # from /sys, no helper asked (neither by a lease, refused as before): a virtual
        # interface, python-can's virtual bus, usbip-host not loaded
        for bid, want in (("vc", "vcan0 has no USB device behind it"),
                          ("pv", "python-can's virtual bus has no USB adapter.")):
            got = view(bid)
            assert got["available"] is False and got["problem"].startswith(want) and \
                not got["retry"], got
            assert lab.state.can.status(bid)["lend"]["problem"] == got["problem"]
            assert lab.take(bid=bid)[0] == 409, "a lease is refused as before"
        os.rmdir(os.path.join(lab.sysfs, "bus", "usb", "drivers", "usbip-host"))
        got = view()
        assert got["problem"] == lend_mod.NO_USBIP_HOST and got["available"] is False, got
        assert lab.state.can.status("lab")["lend"]["problem"] == lend_mod.NO_USBIP_HOST
        status, err = lab.take()
        assert status == 409 and err["detail"] == lend_mod.NO_USBIP_HOST, err
        assert asked() == 1, asked()
        os.makedirs(os.path.join(lab.sysfs, "bus", "usb", "drivers", "usbip-host"))
        # what the helper says: the adapter is not on its allow-list (asked again a minute
        # later, or after a refused lease); the button may try again
        lab.state.config.get_can_bus("lab").adapter.channel = "can7"
        lab.clock.t += lend_mod.CHECK_S
        got = view()
        assert asked() == 2 and "no USB device behind can7" in got["problem"] and \
            got["available"] is False and got["retry"] is True, (asked(), got)
        assert "no USB device behind can7" in lab.state.can.status("lab")["lend"]["problem"]
        lab.state.config.get_can_bus("lab").adapter.channel = "can0"
        assert "can7" in view()["problem"], "(held until asked again)"
        status, got = lab.take()
        assert status == 201, got
        assert lab.api("DELETE", "lab/lend")[0] == 200
        got = view()
        assert got["available"] is True and got["problem"] == "", got
    with Lab(bus(), helper=False) as lab:
        got = lab.api("GET", "lab/lend", VIEW_TOKEN)[1]
        assert got["problem"].startswith("Lending needs the ser2netweb helper") and \
            got["retry"] is True, got
        assert lab.take()[0] == 409
    print("the lending's view and status say why not: no USB device (vcan), python-can's "
          "virtual bus, usbip-host (from /sys), the helper's allow-list, no helper (asked at "
          "most once a minute); a lease is still refused with 409  OK")


def test_takeover_and_open_lending():
    # a restarted ser2netweb: the helper still has the adapter lent out
    lab = Lab(bus())
    lab.helper.exports["1-2"] = {"lease": "abc123", "bus": "lab", "user": "api-token:ops",
                                 "name": "1-2.k3f9a2x7q1m4", "peer": "127.0.0.1",
                                 "until": lab.clock.t + 600, "since": lab.clock.t - 60,
                                 "driver": "usb", "sock": socket.socket()}
    with lab:
        assert StubHub.made == [], "no hub for a lent bus"
        lease = lab.lend.lease("lab")
        assert lease is not None and lease.state == "attached" and lease.user == \
            "api-token:ops" and lease.name == "1-2.k3f9a2x7q1m4", lease
        assert lab.state.can.status("lab")["state"] == "lent"
        status, got = lab.api("DELETE", "lab/lend")
        assert status == 200 and ("release", "1-2", "abc123") in lab.helper.calls
        assert StubHub.made and StubHub.made[0].calls == ["init", "start"]
    # without require_lease: an allowed address attaches the device by its own bus id
    with Lab(bus(require_lease=False, allowed_client_ips=["127.0.0.1"])) as lab:
        assert lab.off_loop(devlist, lab.port) == [("1-2", 0x0BFD, 0x0117)]
        a = attach(lab, "1-2")
        assert a.status == 0 and a.record["busid"] == "1-2"
        lease = lab.lend.lease("lab")
        assert lease.implicit and lease.user == "usbip client 127.0.0.1" and \
            lease.state == "attached" and lab.state.can.hub("lab") is None, lease
        assert lease.until == lab.clock.t + 240 * 60
        a.close()
        with socket.socket() as c:   # another address: not even answered
            c.bind(("127.0.0.3", 0))
            c.settimeout(5)
            c.connect(("127.0.0.1", lab.port))
            c.sendall(struct.pack(">HHI", 0x0111, 0x8005, 0))
            try:
                assert c.recv(10) == b""
            except (ConnectionResetError, ConnectionAbortedError):  # (Windows: 10053 too)
                pass
    print("a restarted ser2netweb takes over what the helper has lent (no hub); without "
          "require_lease an allowed address attaches by the device's bus id, another one "
          "gets no answer  OK")


def test_real_client():
    if not os.path.exists(USBIP) or shutil.which("bash") is None:
        print(f"SKIP the Linux usbip client: {USBIP} is not installed")
        return
    with Lab(bus()) as lab:
        status, got = lab.take()
        name = got["lease"]["attach_busid"]

        def usbip_cmd(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run([USBIP, "--tcp-port", str(lab.port), *args],
                                  capture_output=True, text=True, timeout=60)

        listed = lab.off_loop(usbip_cmd, "list", "-r", "127.0.0.1")
        if "linux-tools" in listed.stderr or "not found" in listed.stderr.lower() and \
                listed.returncode == 2:
            print(f"SKIP the Linux usbip client: {listed.stderr.strip()[:200]}")
            return
        assert listed.returncode == 0, listed
        out = listed.stdout
        assert "Exportable USB devices" in out and f"{name}: " in out and "(0bfd:0117)" in out \
            and RECORD["path"] in out and "(ff/ff/ff)" in out, out
        wrong = lab.off_loop(usbip_cmd, "attach", "-r", "127.0.0.1", "-b", "1-2.wrongtoken12")
        assert wrong.returncode != 0 and "Device not found" in wrong.stderr, wrong
        attached = lab.off_loop(usbip_cmd, "attach", "-r", "127.0.0.1", "-b", name)
        # past the bus id check of the reply ("recv different busid" otherwise): the client
        # then wants its vhci driver, which this test machine has not loaded (or lets no
        # user but root use); with it, the import would be complete
        assert "recv different busid" not in attached.stderr and \
            "Attach Request" not in attached.stderr, attached
        assert attached.returncode == 0 or "vhci" in attached.stderr, attached
        (call,) = [c for c in lab.helper.calls if c[0] == "export"]
        assert call[1:3] == ("1-2", "127.0.0.1") and call[-1] == name, call
    print("the Linux usbip client: list -r shows the lease's device under its bus id, "
          "attach gets past the bus id check, a wrong bus id is 'Device not found'  OK")


def test_usbip_status_in_sysfs():
    root = tempfile.mkdtemp(prefix="s2n_lend_sysfs_")
    try:
        d = os.path.join(root, "bus", "usb", "devices", "1-2")
        os.makedirs(d)
        assert lend_mod.read_usbip_status("1-2", root) is None, "not bound to usbip-host"
        for text, want in (("2\n", 2), ("1\n", 1), ("x", None)):
            with open(os.path.join(d, "usbip_status"), "w") as fh:
                fh.write(text)
            assert lend_mod.read_usbip_status("1-2", root) == want, text
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("an attached lease is watched through sysfs' usbip_status (no helper request)  OK")


def test_nothing_without_lending():
    threads = set(threading.enumerate())
    with Lab({"id": "lab", "name": "LAB", "adapter": {"backend": "socketcan",
                                                      "channel": "can0"}}) as lab:
        assert not lab.lend.servers and lab.lend._task is None
        assert "lend" not in lab.state.can.status("lab")
        assert lab.helper.calls == [], "the helper is not asked"
        assert lab.take()[1]["detail"].startswith("Lending is off")
    left = {t for t in set(threading.enumerate()) - threads if t.name.startswith("usbip")}
    assert not left, left
    print("no bus lends: no listener, no task, no helper call, no lend status  OK")


if __name__ == "__main__":
    # (lending hands the client's connection to Linux's usbip-host through the helper; on
    # Windows ser2netweb refuses a lease, which test_refusals checks there too)
    linux = sys.platform.startswith("linux")
    test_config()
    if linux:
        test_lease_and_attach()
        test_clock_set()
        test_ends()
        test_ends_with_its_holder()
        test_end_waits_for_an_extension()
        test_overlapping_ticks_wait_for_end()
    test_refusals()
    if linux:
        test_status_says_why()
        test_takeover_and_open_lending()
        test_real_client()
    else:
        print("SKIP leases attached, ended and taken over, the usbip client: lending over "
              "USB/IP is a Linux feature (the config and the refusal are checked here)")
    test_usbip_status_in_sysfs()
    test_nothing_without_lending()
    print("\nPASS: CAN adapter lending (USB/IP)")
