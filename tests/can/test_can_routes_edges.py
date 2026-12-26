"""The CAN REST API (/api/v1/can) and its web UI twin (/api/can) at their edges
(ser2netweb/web/routes/can.py), in this process on simulated buses (the buses of
tests/_can_server.py on a simulated bus of their own: "lab" and "peer" take part, "quiet"
listens only, "off" is switched off):

  * what a request may hold: a body that is no JSON (400 invalid_json) or over the API's
    limit (413); a frame that is no object, without its identifier as text, with data that
    is no text, a len that is not the data's, a remote request with data (400, the frame's
    number); a periodic frame with a value of the wrong type (400);
  * a bus edit: a secret sent as null on create is no secret; a port another bus's service
    has is refused on create and on PUT (400 with the reason); a configuration that can't
    be kept (delete, start / stop, the periodic list's remove) answers 400 and changes
    nothing; save-default that can't write config.json 500 save_failed (POSIX), a revert
    that would clash with another bus's live port 409 naming it; an id that is no id 404;
  * transmission: frames still queued after a second answer "queued" and the session waits
    for them, then closes; the periodic list refuses a frame while someone else holds the
    transmit lock (409 locked), a 257th frame (400), and warns when the bus can't send it;
    a stream client's periodic frame is ended by an admin only (an operator 403);
  * a stopped bus: flush, lock, unlock answer 409 stopped; identify on a bus that is gone
    404, on an adapter that blinks (ok), whose helper is missing (the web UI's LED text)
    and with no LED;
  * the adapters list names the buses using a python-can adapter (by interface and
    channel, or by serial number) and leaves a lent adapter's USB/IP copy to nobody;
  * the hub's refusals in the page's language (_hub_text), a failed write as 500
    save_failed, a frame of the error class with its classes, the caller of no token;
  * the traffic history's store that can't be opened does not stop an edit.

Calls the web app in this process (no socket). Run: python3 tests/can/test_can_routes_edges.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._can_server import ADMIN_T, LAB, OFF, OP_T, PEER, PW, QUIET, VIEW_T, config
from tests._server import free_port

from ser2netweb.can.backend import BackendError, NotPermitted
from ser2netweb.can.config import PERIODIC_MAX
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, Frame, TxRequest
from ser2netweb.can.hub import CollectSink
from ser2netweb.can.sim import SimBackend, SimBus
from ser2netweb.config import ConfigError, ConfigWriteError
from ser2netweb.web.routes import can as can_routes

CSRF = "can-routes-edges-csrf"


class LabBackend(SimBackend):
    """The simulated adapter with an LED (`led`: "ok", "helper" (its helper is missing),
    "broken") and, with `limits`, the bit timing limits a Linux driver reports."""
    led = "ok"
    limits = False
    blinks: list = []

    def identify(self, seconds: int) -> None:
        if LabBackend.led == "helper":
            raise NotPermitted("Blinking the LED of lab needs the ser2netweb helper.")
        if LabBackend.led == "broken":
            raise BackendError("the LED's request timed out")
        LabBackend.blinks.append(seconds)

    def link_info(self):
        info = super().link_info()
        if LabBackend.limits:
            info.detail = dict(info.detail or {}, bittiming_const={
                "name": "mcp251xfd", "tseg1_min": 2, "tseg1_max": 256, "tseg2_min": 1,
                "tseg2_max": 128, "sjw_max": 128, "brp_min": 1, "brp_max": 256,
                "brp_inc": 1})
            info.clock = 40_000_000
        return info


class Lab:
    """The web app in this process with the buses of tests/_can_server.py on a simulated bus
    of its own, their hubs running; `backend`: the adapter's class (a SimBackend)."""

    def __init__(self, backend: type | None = None, **extra) -> None:
        self.channel = f"s2n-edges-{uuid.uuid4().hex[:8]}"
        cfg = config(**extra)
        for b in cfg["can_buses"]:
            if b["id"] != OFF:
                b["adapter"]["channel"] = self.channel
        self.app = App(cfg)
        self.state = self.app.state
        if backend is not None:   # (the adapter: a SimBackend of the test's)
            self.state.can.backend_factory = lambda b, lg: backend(b, lg.info)
        self.run(self.state.can.start_all())
        self.until(lambda: all(self.state.can.status(b)["state"] == "running"
                               for b in (LAB, PEER, QUIET)), what="the buses running")
        self._cookies: dict[str, str] = {}

    def __enter__(self) -> Lab:
        return self

    def __exit__(self, *exc) -> None:
        self.app.__exit__(*exc)
        SimBus.discard(self.channel)

    def run(self, coro):
        return self.app.loop.run_until_complete(coro)

    def until(self, predicate, timeout: float = 15.0, what: str = "") -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            self.run(asyncio.sleep(0.02))

    def hub(self, bid: str = LAB):
        return self.state.can.hub(bid)

    def api(self, method: str, path: str, body=None, token: str = OP_T, raw: bytes = None,
            content_type: str = "application/json"):
        """A REST call under /api/v1/can: (status, the JSON answer)."""
        headers = {"Authorization": f"Bearer {token}"}
        if raw is not None:
            headers["Content-Type"] = content_type
        st, _h, text = self.app.call(method, f"/api/v1/can{path}", headers=headers,
                                     json_body=body, raw_body=raw)
        return st, _answer(text)

    def cookie(self, user: str) -> str:
        if user not in self._cookies:
            st, h, _ = self.app.call("POST", "/login", fields={
                "username": user, "password": PW, "_csrf": CSRF},
                headers={"Cookie": f"ser2net_csrf={CSRF}"})
            assert st == 303, st
            self._cookies[user] = (f"ser2net_csrf={CSRF}; "
                                   f"ser2net_session={cookies(h)['ser2net_session'][0]}")
        return self._cookies[user]

    def ui(self, method: str, path: str, body=None, user: str = "op", raw: bytes = None):
        """A web UI call under /api/can (the session cookie, the CSRF header)."""
        headers = {"Cookie": self.cookie(user), "X-CSRF-Token": CSRF}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        st, _h, text = self.app.call(method, f"/api/can{path}", headers=headers,
                                     json_body=body, raw_body=raw)
        return st, _answer(text)


def _answer(text: str):
    """A JSON answer (the text of one that is none: a plain 413)."""
    try:
        return json.loads(text) if text.strip() else None
    except ValueError:
        return text


class Refusing:
    """While it is in effect the configuration can't be kept (its validate_for_save raises):
    every edit is refused as a save that fails would be."""

    def __init__(self, lab: Lab, error: Exception) -> None:
        self.config, self.error = lab.state.config, error

    def __enter__(self) -> Refusing:
        def refuse():
            raise self.error
        self.config.validate_for_save = refuse
        return self

    def __exit__(self, *exc) -> None:
        del self.config.validate_for_save


def test_pure_parts():
    # a frame of the error class has its classes named
    err = Frame(seq=7, ts=1, hw=0, can_id=CAN_ERR_FLAG | 0x40, flags=0, length=8,
                data=bytes(8), origin=0)
    out = can_routes.frame_json(err)
    assert out["err"] is True and out["classes"] and isinstance(out["classes"], list), out
    # the frames of POST .../send: what is wrong with each
    for d, text in ((["123"], "A frame is a JSON object."),
                    ({"id": 0x123}, "identifier as text"),
                    ({"id": "123", "data": 1234}, "The data of a frame is hex text."),
                    ({"id": "123", "data": "0102", "len": 3}, "len is 3, but the data has 2"),
                    ({"id": "123", "data": "01", "rtr": True}, "A remote request carries no "
                                                               "data."),
                    ({"id": "123", "dlc": 9, "data": "00" * 7},
                     "A DLC of 9 to 15 is for a classic frame with 8 data bytes")):
        try:
            can_routes.tx_request(d, 1)
        except ValueError as e:
            assert text in str(e), (d, str(e))
        else:
            raise AssertionError(f"taken: {d}")
    req, ref = can_routes.tx_request({"id": "18DAF110x", "rtr": True, "len": 4, "ref": 9}, 3)
    assert req.can_id & CAN_EFF_FLAG and req.length == 4 and req.data == b"" and ref == 9
    # a refused frame's result: its own error text first, else the code's
    assert can_routes._tx_result({"result": "failed", "error": "bus-off"}, 4)["error"] == \
        "bus-off"
    assert can_routes._tx_result({"result": "locked"}, 4)["error"] == \
        can_routes.TX_REFUSALS["locked"]
    assert "error" not in can_routes._tx_result({"result": "sent", "seq": 3}, 4)
    # who calls without a token: a viewer that never acts
    c = can_routes.caller_of_token(None, "10.0.0.9")
    assert (c.user, c.role, c.rest, c.rank, c.ip) == ("api-token", "viewer", True, 1, "10.0.0.9")
    # ... and a web request without a session has no caller
    from starlette.requests import Request
    assert can_routes.caller_of_session(Request({"type": "http", "headers": [],
                                                 "state": {}})) is None
    # the hub's refusals in the page's language; an unknown code keeps its detail
    texts = {code: can_routes._hub_text(code, "DETAIL") for code in (
        "not-allowed", "locked", "stopped", "not-managed", "not-permitted", "not-supported",
        "failed", "not-bus-off")}
    assert len(set(texts.values())) == len(texts), texts
    assert texts["failed"] == "The adapter failed: DETAIL" and "DETAIL" not in texts["locked"]
    assert can_routes._hub_text("something-new", "as it was") == "as it was"
    # a save that failed: 500 save_failed; a refusal: 400 validation
    resp = can_routes._not_saved(ConfigWriteError("Could not save config.json: disk full"))
    assert resp.status_code == 500 and json.loads(resp.body) == {
        "error": "save_failed", "detail": "Could not save config.json: disk full"}
    resp = can_routes._not_saved(ConfigError("no"))
    assert resp.status_code == 400 and json.loads(resp.body)["error"] == "validation"
    print("frame_json names an error frame's classes; each bad frame of a send says why; "
          "tx results, a tokenless caller, the hub's texts and failed saves  OK")


def test_requests_and_edits(lab: Lab):
    # bodies that are no JSON, or too large for the API
    for method, path in (("PUT", f"/buses/{LAB}"), ("POST", f"/buses/{LAB}/send"),
                         ("POST", f"/buses/{LAB}/periodic"), ("PUT", f"/buses/{LAB}/settings"),
                         ("POST", f"/buses/{LAB}/lock")):
        st, ans = lab.api(method, path, raw=b"{nope", token=ADMIN_T)
        assert st == 400 and ans["error"] == "invalid_json", (path, st, ans)
    st, _ans = lab.api("POST", f"/buses/{LAB}/send", raw=b"[" + b"1," * (1_200_000) + b"1]")
    assert st == 413, st
    st, ans = lab.api("POST", f"/buses/{LAB}/periodic", {"can_id": "123", "period_ms": "often"})
    assert st == 400 and ans["error"] == "validation" and "period_ms" in ans["detail"], ans
    # create: a secret sent as null is none; a port another bus's service has is refused
    port = free_port()
    st, made = lab.api("POST", "/buses", token=ADMIN_T, body={
        "name": "made", "adapter": {"backend": "sim", "channel": lab.channel},
        "mqtt": {"password": None, "client_key_password": None},
        "services": {"slcan": {"enabled": True, "bind_ip": "127.0.0.1", "port": port}}})
    assert st == 201 and made["mqtt"]["password"] == "" and made["services"]["slcan"]["port"] \
        == port, (st, made)
    st, ans = lab.api("POST", "/buses", token=ADMIN_T, body={
        "name": "clash", "adapter": {"backend": "sim", "channel": lab.channel},
        "services": {"socketcand": {"enabled": True, "bind_ip": "127.0.0.1", "port": port}}})
    assert st == 400 and ans["error"] == "validation" and str(port) in ans["detail"], ans
    assert [b.name for b in lab.state.config.can_buses].count("clash") == 0
    st, ans = lab.api("PUT", f"/buses/{PEER}", token=ADMIN_T, body={
        "name": "peer", "adapter": {"backend": "sim", "channel": lab.channel},
        "services": {"socketcand": {"enabled": True, "bind_ip": "127.0.0.1", "port": port}}})
    assert st == 400 and str(port) in ans["detail"], ans
    assert lab.state.config.get_can_bus(PEER).services.socketcand.enabled is False
    # a configuration that can't be kept: delete, stop and start answer 400, nothing changes
    with Refusing(lab, ConfigError("The configuration is refused (test).")):
        st, ans = lab.api("DELETE", f"/buses/{made['id']}", token=ADMIN_T)
        assert st == 400 and ans == {"error": "validation",
                                     "detail": "The configuration is refused (test)."}, ans
        st, ans = lab.api("POST", f"/buses/{LAB}/stop")
        assert st == 400 and ans["error"] == "validation", ans
    assert lab.state.config.get_can_bus(made["id"]) is not None and lab.hub(LAB) is not None
    st, ans = lab.api("DELETE", f"/buses/{made['id']}", token=ADMIN_T)
    assert st == 200 and ans["deleted"] == made["id"], ans
    # live and default: an id that is no id; a save that can't write config.json
    st, ans = lab.api("POST", "/buses/no!id/save-default", token=ADMIN_T)
    assert st == 404 and ans["error"] == "not_found", ans
    lab.state.config.get_can_bus(LAB).notes = "changed live"
    if os.name == "posix" and os.geteuid() != 0:
        os.chmod(lab.app.tmp, 0o500)   # config.json can't be replaced
        try:
            st, ans = lab.api("POST", f"/buses/{LAB}/save-default", token=ADMIN_T)
        finally:
            os.chmod(lab.app.tmp, 0o700)
        assert st == 500 and ans["error"] == "save_failed" and \
            ans["detail"].startswith("Could not save config.json"), (st, ans)
        assert lab.state.saved.get_can_bus(LAB).notes == ""
    else:
        print("SKIP: save-default that can't write config.json (POSIX, not root)")
    print("bad JSON 400, a body over the limit 413, a periodic value of the wrong type 400; "
          "null secrets; port clashes on create and PUT; edits that can't be kept change "
          "nothing; a bad id 404; save-default that can't write 500  OK")


def test_revert_clash(lab: Lab):
    """A revert that would take a port another bus now has live: 409, naming it."""
    p1, p2 = free_port(), free_port()
    svc = {"enabled": True, "bind_ip": "127.0.0.1"}
    st, made = lab.api("POST", "/buses", token=ADMIN_T, body={
        "name": "first", "adapter": {"backend": "sim", "channel": lab.channel},
        "services": {"slcan": dict(svc, port=p1)}})
    assert st == 201, made
    st, _ = lab.api("POST", f"/buses/{made['id']}/save-default", token=ADMIN_T)
    assert st == 200
    st, _ = lab.api("PATCH", f"/buses/{made['id']}", token=ADMIN_T,
                    body={"services": {"slcan": {"port": p2}}})
    assert st == 200
    st, _ = lab.api("PATCH", f"/buses/{QUIET}", token=ADMIN_T,
                    body={"services": {"slcan": dict(svc, port=p1)}})
    assert st == 200
    st, ans = lab.api("POST", f"/buses/{made['id']}/revert", token=ADMIN_T)
    assert st == 409 and ans["error"] == "conflict" and str(p1) in ans["detail"], (st, ans)
    assert lab.state.config.get_can_bus(made["id"]).services.slcan.port == p2
    print("a revert that would clash with another bus's live port: 409 with the reason  OK")


def test_transmission(lab: Lab):
    hub = lab.hub(LAB)
    # the second frame waits 2.5 s: it is queued in the answer, the session waits for it
    st, ans = lab.api("POST", f"/buses/{LAB}/send", body={"frames": [
        {"id": "101", "data": "01", "ref": 1},
        {"id": "102", "data": "02", "ref": 2, "gap_us": 2_500_000}]})
    results = [r["result"] for r in ans["results"]]
    assert st == 200 and results[0] in ("sent", "queued") and results[1] == "queued", ans
    assert sum(ans["summary"].values()) == 2 and ans["summary"]["queued"] >= 1, ans
    assert any(s.kind == "api" for s in hub.sessions()), "the session waits for its frame"
    lab.until(lambda: not any(s.kind == "api" for s in hub.sessions()), what="the linger")
    assert hub.snapshot()["totals"]["tx"] >= 2
    # the periodic list: another's transmit lock, the 257th frame, a bus that can't send
    hub.lock_take("someone", ["tx"], 60, "testing", role="operator", peer="")
    st, ans = lab.api("POST", f"/buses/{LAB}/periodic", {"can_id": "123", "period_ms": 100})
    assert st == 409 and ans["reason"] == "locked" and "someone holds" in ans["detail"], ans
    st, ans = lab.ui("POST", f"/buses/{LAB}/periodic", {"can_id": "123", "period_ms": 100})
    assert st == 409 and ans["detail"] == can_routes._hub_text("locked", ""), ans
    hub.lock_release("someone", ["tx"], role="operator", peer="")
    stored = lab.state.config.get_can_bus(LAB)
    saved = list(stored.tx.periodic)
    from ser2netweb.can.config import PeriodicJob
    stored.tx.periodic = [PeriodicJob(id=f"{i:016x}", can_id="123", period_ms=1000.0,
                                      enabled=False) for i in range(PERIODIC_MAX)]
    st, ans = lab.api("POST", f"/buses/{LAB}/periodic", {"can_id": "124", "period_ms": 100})
    assert st == 400 and f"At most {PERIODIC_MAX} periodic frames" in ans["detail"], ans
    stored.tx.periodic = saved
    st, ans = lab.api("POST", f"/buses/{QUIET}/periodic", {"can_id": "125", "period_ms": 100},
                      token=ADMIN_T)
    assert st == 201 and ans["warnings"] == [
        "it is sent once the bus takes part and transmission is on"], ans
    st, ans = lab.ui("POST", f"/buses/{QUIET}/periodic", {"can_id": "126", "period_ms": 100},
                     user="admin")
    assert st == 201 and ans["warnings"] and "transmission is on" in ans["warnings"][0], ans
    # a configuration that can't be kept: the frame stays in the list
    job = ans["job"]["id"]
    with Refusing(lab, ConfigError("refused")):
        st, ans = lab.api("DELETE", f"/buses/{QUIET}/periodic/{job}", token=ADMIN_T)
    assert st == 400 and any(j.id == job for j in
                             lab.state.config.get_can_bus(QUIET).tx.periodic), ans
    # a stream client's periodic frame: an admin ends it, an operator may not
    s = hub.open_session("native", "op2", "operator", "10.0.0.5", True, CollectSink())
    try:
        jid = hub.periodic_add(s, TxRequest(0, 0x130, 0, 1, b"\x01", 0, 0), 50_000_000)
        st, ans = lab.api("GET", f"/buses/{LAB}/periodic")
        assert st == 200 and [j["id"] for j in ans["session_jobs"]] == [jid], ans
        st, ans = lab.api("DELETE", f"/buses/{LAB}/periodic/{jid}")
        assert st == 403 and ans["error"] == "forbidden" and "admin" in ans["detail"], ans
        st, ans = lab.ui("DELETE", f"/buses/{LAB}/periodic/{jid}")
        assert st == 403 and "only an admin may end it" in ans["detail"], ans
        st, ans = lab.api("DELETE", f"/buses/{LAB}/periodic/{jid}", token=ADMIN_T)
        assert st == 200 and ans["deleted"] == jid and ans["session_jobs"] == [], ans
        assert any(r.get("action") == "api_can_periodic_remove" and "(a client's)" in
                   r.get("detail", "") for r in lab.state.read_audit())
        st, ans = lab.api("DELETE", f"/buses/{LAB}/periodic/{jid}", token=ADMIN_T)
        assert st == 404, ans
    finally:
        hub.close_session(s)
    print("frames still queued after a second: queued, the session waits for them; the "
          "periodic list: another's lock 409, the 257th 400, warnings on a bus that can't "
          "send, a refused remove keeps it; a stream client's frame: admins only  OK")


def test_stopped_and_identify(lab: Lab):
    for method, path, body in (("POST", "flush", None), ("POST", "lock", {"kinds": ["tx"]}),
                               ("DELETE", "lock", None)):
        st, ans = lab.api(method, f"/buses/{OFF}/{path}", body)
        assert st == 409 and ans["reason"] == "stopped", (path, st, ans)
    st, ans = lab.api("POST", "/buses/nope00000001/identify", {"seconds": 3})
    assert st == 404 and ans["error"] == "not_found", ans
    LabBackend.blinks = []
    LabBackend.led = "ok"
    st, ans = lab.api("POST", f"/buses/{LAB}/identify", {"seconds": 3})
    assert st == 200 and ans == {"id": LAB, "ok": True, "seconds": 3} and \
        LabBackend.blinks == [3], ans
    LabBackend.led = "helper"
    st, ans = lab.ui("POST", f"/buses/{LAB}/identify", {"seconds": 2})
    assert st == 409 and ans["reason"] == "not-permitted" and ans["detail"].startswith(
        "The adapter’s LED can’t be blinked from here: Blinking the LED"), ans
    st, ans = lab.api("POST", f"/buses/{LAB}/identify", {"seconds": 2})
    assert st == 409 and ans["detail"] == "Blinking the LED of lab needs the ser2netweb " \
                                          "helper.", ans
    LabBackend.led = "broken"
    st, ans = lab.ui("POST", f"/buses/{LAB}/identify")
    assert st == 409 and ans["reason"] == "failed" and \
        ans["detail"] == "The adapter failed: the LED's request timed out", ans
    LabBackend.led = "ok"
    assert LabBackend.blinks == [3]
    print("a stopped bus: flush / lock / unlock 409; identify: a gone bus 404, a blink, a "
          "missing helper (the UI's LED text), a failed LED  OK")


def test_adapters_in_use(lab: Lab):
    cfg = lab.state.config

    async def edit():
        async with lab.state.edit_config():
            peer, quiet = cfg.get_can_bus(PEER), cfg.get_can_bus(QUIET)
            peer.adapter.backend = "pythoncan"
            peer.adapter.pythoncan.interface, peer.adapter.pythoncan.channel = "kvaser", "1"
            quiet.adapter.backend = "pythoncan"
            quiet.adapter.pythoncan.interface = "kvaser"
            quiet.adapter.match.serial = "kvaser-70001"

    lab.run(edit())
    found = [{"backend": "pythoncan", "interface": "kvaser", "channel": "1"},
             {"backend": "pythoncan", "interface": "kvaser", "channel": "0",
              "adapter": {"match": {"serial": "70001"}}},
             {"backend": "pythoncan", "interface": "pcan", "channel": "1"},
             {"backend": "sim", "channel": lab.channel},
             {"backend": "sim", "channel": lab.channel, "via_usbip": True}]
    lab.state.can.adapters = lambda: [dict(a) for a in found]
    lend = lab.state.can.lend
    lend.is_lent = lambda bid: bid == LAB
    try:
        st, ans = lab.api("GET", "/adapters", token=VIEW_T)
    finally:
        del lab.state.can.adapters
        del lend.is_lent
    assert st == 200, ans
    used = [a["used_by"] for a in ans["adapters"]]
    sim = [b.label() for b in cfg.can_buses
           if b.adapter.backend == "sim" and b.adapter.channel == lab.channel]
    assert "lab" in sim and "peer" not in sim, sim
    assert used == [["peer"], ["quiet"], [], sim, [n for n in sim if n != "lab"]], used
    print("the adapters list: a python-can adapter is used by interface and channel or by "
          "serial number; a lent adapter's USB/IP copy is nobody's  OK")


def test_history_store_fails(lab: Lab):
    async def broken(key):
        raise OSError("disk full")

    lab.state.history.ensure = broken
    try:
        st, ans = lab.api("POST", f"/buses/{LAB}/restart")
        assert st == 200 and ans["action"] == "restart" and ans["changed"] is True, ans
    finally:
        del lab.state.history.ensure
    lab.until(lambda: lab.state.can.status(LAB)["state"] == "running", what="lab again")
    print("the traffic history's store that can't be opened does not stop a restart  OK")


def main():
    test_pure_parts()
    with Lab(backend=LabBackend) as lab:
        test_requests_and_edits(lab)
        test_revert_clash(lab)
        test_transmission(lab)
        test_stopped_and_identify(lab)
        test_adapters_in_use(lab)
        test_history_store_fails(lab)
    print("\nPASS: the CAN routes at their edges")


if __name__ == "__main__":
    main()
