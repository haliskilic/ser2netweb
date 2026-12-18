"""Lending a CAN bus's adapter (ser2netweb/can/lend.py) at its edges: the pure checks, a
listener that can't bind, a helper that fails or goes away at each step, and leases that
change while the helper works. The stand-ins (hub, helper, /sys, the web app in this
process) are those of tests/can/test_can_lend.py.

  * pure parts: ip_allowed() refuses what is no address; usb_behind() refuses odd interface
    names and finds no USB device behind a built-in controller; holder_problem() for a
    token whose account can't sign in or acts below operator, and for an account that was
    deleted or can't sign in; resolve() by USB path, with nothing to go by, and with two
    devices behind one interface;
  * the listener: a port that is taken is a bind error the bus's status and a lease's
    refusal name, logged once, tried again every RETRY_BIND_S, then listening; lending
    switched off stops the listener and forgets its bind error;
  * the helper: its usb.status failing (the bus's why_not, the device list), a device it
    has lent out already, a lease of a bus that does not exist or whose hub won't stop
    (nothing kept), an extension while attached without the helper or refused by it, a
    give back while the helper is gone (warned, the lease still ends);
  * an attach: no helper, the helper refusing (adapter missing: "no device", else "not
    available"), a reply without the device record (the lease's own), the lease ending
    while the helper exports it (given back at once); without require_lease: no helper,
    a device that is lent out already, a hub that won't stop;
  * the watch: a failing look at the leases is logged and the watch goes on.

All but the pure parts are Linux only, as in test_can_lend.py (else SKIP).
Run: python3 tests/can/test_can_lend_edges.py   (binds 127.0.0.1: use the netns runner)
"""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.can.test_can_lend import (ADMIN_TOKEN, OP_TOKEN, Lab, app_config, attach, bus,
                                     devlist, pw_hash)

from ser2netweb.can import helperclient as hc
from ser2netweb.can import lend as lend_mod
from ser2netweb.can import usbip
from ser2netweb.can.config import CanBusConfig
from ser2netweb.config import AppConfig
from ser2netweb.web import auth

LINUX = sys.platform.startswith("linux")


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def _bus_cfg(**adapter) -> CanBusConfig:
    return CanBusConfig.from_dict({"id": "b", "name": "B", "adapter": {
        "backend": "socketcan", **adapter}})


def _device(busid: str, net: str, serial: str = "") -> dict:
    return {"busid": busid, "vid": "0bfd", "pid": "0117", "serial": serial,
            "product": "Leaf", "interfaces": [{"name": f"{busid}:1.0", "net": [net]}]}


def _logs(lab) -> list[str]:
    return list(lab.app.lines)


# --------------------------------------------------------------------------- pure parts
def test_pure_parts():
    assert lend_mod.ip_allowed([], "anything") is True, "an empty list: everyone"
    assert lend_mod.ip_allowed(["10.0.0.0/8"], "10.1.2.3")
    assert lend_mod.ip_allowed(["10.0.0.0/8"], "not-an-ip") is False
    assert lend_mod.ip_allowed(["10.0.0.0/8"], "::1") is False
    sysfs = tempfile.mkdtemp(prefix="s2n_lend_edges_")
    try:
        for odd in ("", "can0/../x", ".", ".."):
            assert lend_mod.usb_behind(odd, sysfs) is None, odd
        assert lend_mod.usb_behind("can7", sysfs) is None, "no such interface"
        if LINUX:   # (a /sys with symbolic links)
            # a controller built into the computer: a device, but no USB one up the tree
            ctrl = os.path.join(sysfs, "devices", "platform", "soc", "can-ctrl")
            os.makedirs(ctrl)
            net = os.path.join(sysfs, "class", "net", "can7")
            os.makedirs(net)
            os.symlink(ctrl, os.path.join(net, "device"))
            assert lend_mod.usb_behind("can7", sysfs) is False
        assert lend_mod.read_usbip_status("1-2", sysfs) is None
        status = os.path.join(sysfs, "bus", "usb", "devices", "1-2")
        os.makedirs(status)
        with open(os.path.join(status, "usbip_status"), "w") as fh:
            fh.write("junk\n")
        assert lend_mod.read_usbip_status("1-2", sysfs) is None, "not a number"
        with open(os.path.join(status, "usbip_status"), "w") as fh:
            fh.write("2\n")
        assert lend_mod.read_usbip_status("1-2", sysfs) == 2
    finally:
        shutil.rmtree(sysfs, ignore_errors=True)

    # holder_problem: tokens and accounts that may no longer hold a lease
    users = [{"username": "lu", "password_hash": pw_hash(), "role": "operator",
              "pwd_version": 1, "source": "ldap"},
             {"username": "viv", "password_hash": pw_hash(), "role": "viewer",
              "pwd_version": 1},
             {"username": "olga", "password_hash": pw_hash(), "role": "operator",
              "pwd_version": 1}]
    tokens = [{"id": "00000000000000c1", "name": "ldap-tok", "role": "operator",
               "sha256": auth.hash_token("s2n_edge-1"), "user": "lu", "source": "ldap"},
              {"id": "00000000000000c2", "name": "viv-tok", "role": "operator",
               "sha256": auth.hash_token("s2n_edge-2"), "user": "viv", "source": "local"},
              {"id": "00000000000000c3", "name": "olga-tok", "role": "operator",
               "sha256": auth.hash_token("s2n_edge-3"), "user": "olga", "source": "local"}]
    base = app_config()
    cfg = AppConfig.from_dict({**base, "users": base["users"] + users,
                               "personal_tokens": tokens})

    def lease(user, **kw):
        return lend_mod.Lease(id="l1", bus="lab", user=user, client="127.0.0.1", name="1-2.x",
                              busid="1-2", vid="", pid="", serial="", **kw)

    now = time.time()
    assert lend_mod.holder_problem(cfg, lease("lu", token="00000000000000c1",
                                              token_label="ldap-tok"), now) == \
        "ldap-tok: the token's account is gone or can't sign in"
    assert lend_mod.holder_problem(cfg, lease("viv", token="00000000000000c2"), now) == \
        "viv: the token acts below operator now"
    assert lend_mod.holder_problem(cfg, lease("olga", token="00000000000000c3"), now) == ""
    assert lend_mod.holder_problem(cfg, lease("ghost", account=True), now) == \
        "ghost: the account was deleted"
    assert lend_mod.holder_problem(cfg, lease("lu", account=True), now) == \
        "lu: the account can't sign in"
    assert lend_mod.holder_problem(cfg, lease("olga", account=True), now) == ""
    assert lend_mod.holder_problem(cfg, lease("api-token:ops"), now) == "", "no check"

    # resolve(): the USB path, nothing to go by, two devices behind one interface
    devices = [_device("1-2", "can0", "111"), _device("1-3", "can0", "222"),
               {"busid": 5}, dict(_device("1-4", "can1"), present=False)]
    dev, why = lend_mod.resolve(_bus_cfg(channel="can0", match={"usb_path": "1-3"}), devices)
    assert dev["busid"] == "1-3" and why == ""
    dev, why = lend_mod.resolve(_bus_cfg(channel="can0", match={"usb_path": "9-9"}), devices)
    assert dev is None and "no USB device at USB path 9-9" in why and "bus id 1-2" in why, why
    dev, why = lend_mod.resolve(_bus_cfg(channel="can0"), devices)
    assert dev is None and why == ("More than one USB device behind can0: set "
                                   "adapter.match.serial."), why
    dev, why = lend_mod.resolve(_bus_cfg(channel=""), devices)
    assert dev is None and "no USB device of this bus" in why, why
    dev, why = lend_mod.resolve(_bus_cfg(channel="can1"), devices)
    assert dev is None and "behind can1" in why, "a device that is not present"
    dev, why = lend_mod.resolve(_bus_cfg(channel="can0"), [])
    assert why.endswith("the allow-listed ones here: none."), why
    print("pure parts: ip_allowed, usb_behind (odd names, a built-in controller), "
          "read_usbip_status, holder_problem (token and account cases), resolve (USB path, "
          "nothing to go by, two devices, not present)  OK")


# --------------------------------------------------------------------------- the listener
def test_listener_cant_bind():
    lab = Lab(bus())
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    blocker.bind(("127.0.0.1", lab.port))
    blocker.listen(1)
    try:
        with lab:
            key = ("127.0.0.1", lab.port)
            assert key in lab.lend.bind_errors and not lab.lend.servers, lab.lend.bind_errors
            told = [m for m in _logs(lab) if "can't listen on" in m]
            assert len(told) == 1 and "tried again every 10 s" in told[0], told
            problem = lab.state.can.status("lab")["lend"]["problem"]
            assert problem.startswith(f"The USB/IP listener on 127.0.0.1:{lab.port} could not "
                                      "start: "), problem
            status, err = lab.take()
            assert status == 409 and "could not start" in err["detail"], (status, err)
            # tried again: still taken (not logged again), then free
            lab.clock.t += lend_mod.RETRY_BIND_S
            lab.run(lab.lend.tick())
            assert len([m for m in _logs(lab) if "can't listen on" in m]) == 1
            blocker.close()
            lab.clock.t += lend_mod.RETRY_BIND_S - 1
            lab.run(lab.lend.tick())
            assert key in lab.lend.bind_errors, "not before RETRY_BIND_S"
            lab.clock.t += 1
            lab.run(lab.lend.tick())
            assert key in lab.lend.servers and not lab.lend.bind_errors
            assert lab.state.can.status("lab")["lend"]["problem"] == ""
            # lending switched off for every bus: the listener stops
            lab.run(lab.lend.apply([]))
            assert not lab.lend.servers
            assert any(f"stopped listening on 127.0.0.1:{lab.port}" in m for m in _logs(lab))
            # a bind error of a listener nobody wants any more is forgotten
            lab.lend.bind_errors[("127.0.0.1", 1)] = "test"
            lab.run(lab.lend.apply([]))
            assert not lab.lend.bind_errors
    finally:
        blocker.close()
    print("the listener: a taken port is a bind error (status, refusal, logged once), tried "
          "again every RETRY_BIND_S; lending off stops it and forgets bind errors  OK")


# --------------------------------------------------------------------------- the helper
def test_helper_failures():
    off_bus = dict(bus("lab2"), enabled=False)
    off_bus["adapter"] = {"backend": "socketcan", "channel": "can1"}
    with Lab(bus(), off_bus) as lab:
        cfg = lab.state.config.get_can_bus("lab")
        # usb.status fails: the bus says so (asked once); devlist has nothing
        lab.helper.fail = hc.HelperError("the helper's socket timed out")
        lab.run(lab.lend.check(cfg))
        assert lab.lend.why_not(cfg) == "the helper's socket timed out"
        lab.helper.fail = None
        lab.clock.t += lend_mod.CHECK_FAILED_S
        lab.run(lab.lend.check(cfg))
        assert lab.lend.why_not(cfg) == ""
        # a bus that is switched off can't be lent
        off = lab.state.config.get_can_bus("lab2")
        assert lab.lend.problem(off) == "The CAN bus is switched off."
        # a device the helper has lent out already
        lab.helper.exports["1-2"] = {"lease": "other", "peer": "10.0.0.9", "sock": socket.socket()}
        status, err = lab.take()
        assert status == 409 and err["detail"] == "The helper has lent 1-2 out already.", err
        lab.helper.exports.pop("1-2")["sock"].close()
        # no such bus (the lending's own check)
        try:
            lab.run(lab.lend.take("nope", user="x", client="127.0.0.1"))
        except lend_mod.LendError as e:
            assert e.code == "not_found", e.code
        else:
            raise AssertionError("a lease of no bus")
        # the hub won't stop: nothing is kept
        real = lab.state.can.begin_lend

        async def refuse(bus_id):
            raise RuntimeError("the hub would not stop")

        lab.state.can.begin_lend = refuse
        try:
            lab.run(lab.lend.take("lab", user="x", client="127.0.0.1"))
        except RuntimeError as e:
            assert "would not stop" in str(e)
        else:
            raise AssertionError("the lease went on")
        assert lab.lend.lease("lab") is None
        lab.state.can.begin_lend = real
        # a lease, attached; extending it needs the helper
        status, got = lab.take({"minutes": 30})
        assert status == 201, got
        name = got["lease"]["attach_busid"]
        a = attach(lab, name)
        try:
            assert a.status == 0
            lab.lend.helper = lambda: None
            status, err = lab.take({"minutes": 40})
            assert status == 409 and "helper is not reachable: the lease can't be extended" in \
                err["detail"], err
            lab.lend.helper = lambda: lab.helper

            def no_renew(*_a):
                raise hc.HelperError("renew refused by the helper")

            lab.helper.usb_renew = no_renew
            status, err = lab.take({"minutes": 40})
            assert status == 409 and err["detail"] == "renew refused by the helper", err
            assert lab.lend.lease("lab").until == lab.clock.t + 1800, "not extended"
            # given back while the helper is gone: warned, the lease ends anyway
            lab.lend.helper = lambda: None
            status, body = lab.api("DELETE", "lab/lend")
            assert status == 200 and body["changed"] is True, body
            assert lab.lend.lease("lab") is None
            assert any("giving 1-2 back failed (the helper is not reachable)" in m
                       for m in _logs(lab)), _logs(lab)[-5:]
        finally:
            a.close()
            lab.lend.helper = lambda: lab.helper
    print("the helper: usb.status failing, a switched-off bus, a device lent out already, no "
          "such bus, a hub that won't stop, extending without / refused by the helper, a "
          "give back while it is gone  OK")


def test_attach_failures():
    with Lab(bus()) as lab:
        status, got = lab.take({"minutes": 30})
        assert status == 201, got
        name = got["lease"]["attach_busid"]
        # no helper: "not available", the lease stays reserved
        lab.lend.helper = lambda: None
        a = attach(lab, name)
        assert a.status == usbip.ST_NA, a.status
        a.close()
        assert lab.lend.lease("lab").state == "reserved"
        lab.lend.helper = lambda: lab.helper
        for error, code in ((hc.HelperAdapterMissing("unplugged"), usbip.ST_NODEV),
                            (hc.HelperError("export failed"), usbip.ST_NA)):
            lab.helper.fail = error
            a = attach(lab, name)
            assert a.status == code, (error, a.status)
            a.close()
            assert lab.lend.lease("lab").state == "reserved"
        lab.helper.fail = None
        assert any("could not attach the adapter: export failed" in m for m in _logs(lab))
        # the helper's reply without the device record: the lease's own goes out
        real_export = lab.helper.usb_export

        def bare(sock, **kw):
            real_export(sock, **kw)
            return {"status": 2, "driver": "usb"}

        lab.helper.usb_export = bare
        a = attach(lab, name)
        try:
            assert a.status == 0 and a.record["busid"] == name, a.status
            assert lab.lend.lease("lab").record["busid"] == "1-2"
        finally:
            a.close()
        lab.helper.peer_gone("1-2")
        lab.clock.t += 61
        lab.run(lab.lend.tick())
        lab.clock.t += 61
        lab.run(lab.lend.tick())
        assert lab.lend.lease("lab") is None
        # the lease ends while the helper exports it: given back at once
        status, got = lab.take({"minutes": 30})
        name = got["lease"]["attach_busid"]

        def ends_meanwhile(sock, **kw):
            reply = real_export(sock, **kw)
            with lab.lend._lock:
                lab.lend.leases.pop("lab", None)
            return reply

        lab.helper.usb_export = ends_meanwhile
        a = attach(lab, name)
        assert a.status == usbip.ST_NA, a.status
        a.close()
        assert ("release", "1-2", got["lease"]["id"]) in lab.helper.calls
        # ... and the helper's give back failing then changes nothing for the client
        status, got = lab.take({"minutes": 30})
        assert status == 201, got
        real_release = lab.helper.usb_release

        def release_fails(busid, lease=""):
            real_release(busid, lease)
            raise hc.HelperError("release failed")

        lab.helper.usb_release = release_fails
        a = attach(lab, got["lease"]["attach_busid"])
        assert a.status == usbip.ST_NA, a.status
        a.close()
        lab.helper.usb_release = real_release
        lab.helper.usb_export = real_export
    print("an attach: no helper, the helper refusing (missing / other), a reply without the "
          "record, the lease ending during the export  OK")


def test_attach_without_lease():
    with Lab(bus(require_lease=False)) as lab:
        assert lab.off_loop(devlist, lab.port) == [("1-2", 0x0BFD, 0x0117)]
        # the helper's status can't be read: nothing listed, an attach not answered
        lab.helper.fail = hc.HelperError("status failed")
        assert lab.off_loop(devlist, lab.port) == []
        assert any("the helper's usb.status failed: status failed" in m for m in _logs(lab))
        a = attach(lab, "1-2")
        assert a.status == usbip.ST_NODEV
        a.close()
        lab.helper.fail = None
        # a status without a device list
        real_status = lab.helper.usb_status
        lab.helper.usb_status = lambda: {"usbip_host": True, "devices": "nope"}
        assert lab.off_loop(devlist, lab.port) == []
        lab.helper.usb_status = real_status
        # the device is lent out by the helper already
        lab.helper.exports["1-2"] = {"lease": "x", "peer": "10.0.0.9", "sock": socket.socket()}
        a = attach(lab, "1-2")
        assert a.status == usbip.ST_NODEV and lab.lend.lease("lab") is None
        a.close()
        lab.helper.exports.pop("1-2")["sock"].close()
        # the hub won't stop: the attach fails, logged
        real = lab.state.can.begin_lend

        async def refuse(bus_id):
            raise RuntimeError("the hub would not stop")

        lab.state.can.begin_lend = refuse
        a = attach(lab, "1-2")
        assert a.status == usbip.ST_NODEV and lab.lend.lease("lab") is None, a.status
        a.close()
        assert any("an attach without a lease failed: RuntimeError" in m for m in _logs(lab))
        lab.state.can.begin_lend = real
        # it works again
        a = attach(lab, "1-2")
        try:
            assert a.status == 0 and lab.lend.lease("lab").implicit
        finally:
            a.close()
    print("without require_lease: a failing or odd helper status, a device lent out already, "
          "a hub that won't stop  OK")


def test_watch_goes_on():
    saved = lend_mod.TICK_S
    lend_mod.TICK_S = 0.05   # (the watch's pace; what it does is the same)
    try:
        _watch_goes_on()
    finally:
        lend_mod.TICK_S = saved


def _watch_goes_on():
    with Lab(bus()) as lab:
        status, _got = lab.take({"minutes": 30})
        assert status == 201
        assert lab.lend._task is not None, "a lease: the watch runs"
        calls = []
        real_tick = lab.lend.tick

        async def broken():
            calls.append(1)
            if len(calls) == 1:
                raise ValueError("a bug in tick")
            await real_tick()

        lab.lend.tick = broken

        async def until_two():
            deadline = time.monotonic() + 3 * lend_mod.TICK_S + 5
            while len(calls) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.05)

        lab.run(until_two())
        assert len(calls) >= 2, "the watch went on after the failure"
        assert any("looking at the leases failed: ValueError('a bug in tick')" in m
                   for m in _logs(lab)), _logs(lab)[-5:]
        lab.lend.tick = real_tick
        assert lab.api("DELETE", "lab/lend", ADMIN_TOKEN)[0] == 200
        assert lab.api("DELETE", "lab/lend", OP_TOKEN)[1] == {"changed": False, "ended": None}

        async def until_idle():
            deadline = time.monotonic() + 3 * lend_mod.TICK_S + 5
            while lab.lend._task is not None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)

        lab.run(until_idle())
        assert lab.lend._task is None, "no lease left: the watch ends"
    print("the watch: a failing look at the leases is logged, the next one comes; "
          "no lease left: it ends  OK")


def main():
    test_pure_parts()
    if LINUX:
        test_listener_cant_bind()
        test_helper_failures()
        test_attach_failures()
        test_attach_without_lease()
        test_watch_goes_on()
    else:
        # (as in test_can_lend.py: lending over USB/IP is a Linux feature)
        print("SKIP the listener, the helper, attaches and the watch: lending over USB/IP "
              "is a Linux feature")
    print("\nPASS: CAN lending at its edges")


if __name__ == "__main__":
    main()
