"""A CAN bus's databases, signals, rest-bus simulation, alerts and MQTT settings through the
REST API (/api/v1/can, a bearer token) and the web UI twin (/api/can, the session cookie and
the CSRF header), against a real server with simulated buses (tests/_can_server.py: "lab"
and "peer" take part on one simulated bus; peer may send 100-1FF, 7DF and 18DAxxxxx only):

  * databases: an admin stores a DBC file (the request body, up to 16 MB: its own limit,
    over the API's 2 MiB) and it is attached and decoded with at once; replaced (200), not
    attached (attach=false), removed (detached too); a file that is no database is refused
    and nothing is written; a bad name 400, too large 413; operators and viewers can't;
  * signals: the values the other bus's frames carry, decoded (units, value names, min /
    max), a signal's history for the plot, one frame decoded (the trace's detail), the
    messages with their start values; sending a frame by signal values (the others at
    their start values), with its rolling counter and CRC filled in once the bus has an
    E2E rule; range and name refusals 400; viewers can't send;
  * the rest-bus simulation: an operator plays node SIM (its cycle times; the message the
    bus may not send left out and listed), a live value reaches the other bus, an event
    message is sent on demand, reset, stop; the header says it runs; viewers can't;
  * alerts: a rule switched on in the bus's settings starts at once (no restart); an
    identifier that never comes raises it, the status and the header say so;
  * MQTT: the password and the client key password are never in an answer (********);
    a PATCH or PUT that sends them blank or masked keeps them, null removes them; the
    bridge starts with the setting (its connection state in the status; without paho-mqtt
    "off" and why) and stops with it;
    the bus form never shows them.

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_signals_api.py
"""
from __future__ import annotations

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC
from tests._optional import need
from tests._can_server import (ADMIN_T, LAB, OP_T, PEER, VIEW_T, Api, config, running, signed_in,
                         until)
from tests._server import Server, free_port

RAW = {"Content-Type": "application/octet-stream"}


def put_db(api: Api, bid: str, name: str, data: bytes, query: str = ""):
    return api.call("PUT", f"/buses/{bid}/databases/{name}{query}", raw=data, headers=RAW)


def values(api: Api, bid: str) -> dict:
    st, out = api.get(f"/buses/{bid}/signals")
    assert st == 200, out
    return {(m["name"], s["name"]): s for m in out["messages"] for s in m["signals"]}


def test_signals() -> None:
    with Server(config()) as srv:
        try:
            _signals(srv)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def _signals(srv: Server) -> None:
    base = srv.base
    viewer, operator, admin = Api(base, VIEW_T), Api(base, OP_T), Api(base, ADMIN_T)
    for bid in (LAB, PEER):
        running(admin, bid)

    # ---------------------------------------------------------------- databases
    assert put_db(viewer, LAB, "bus.dbc", DBC.encode())[0] == 403
    st, out = put_db(operator, LAB, "bus.dbc", DBC.encode())
    assert st == 403 and out["detail"] == "an admin token is needed", out
    st, out = put_db(admin, LAB, "../evil.dbc", DBC.encode())
    assert st in (400, 404), (st, out)
    st, out = put_db(admin, LAB, "notes.txt", DBC.encode())
    assert st == 400 and out["reason"] == "bad-name", out
    st, out = put_db(admin, LAB, "junk.dbc", b"BO_ 1 X: 8 Y\n SG_ broken\n")
    assert st == 400 and out["reason"] == "bad-database", out
    st, out = put_db(admin, LAB, "empty.dbc", b"")
    assert st == 400, out
    st, out = put_db(admin, LAB, "huge.dbc", b"x" * ((16 << 20) + 1))
    assert st == 413, (st, str(out)[:200])
    st, out = admin.get(f"/buses/{LAB}/databases")
    assert st == 200 and out["databases"] == [] and out["max_bytes"] == 16 << 20, out
    big = DBC + "\n" * (3 << 20)     # (over the API's own 2 MiB)
    st, out = put_db(admin, LAB, "bus.dbc", big.encode())
    assert st == 201 and out["database"]["messages"] == 6, out
    assert out["database"]["attached"] is True, out["database"]
    assert admin.get(f"/buses/{LAB}")[1]["signals"]["databases"] == ["bus.dbc"]  # (live)
    st, out = put_db(admin, LAB, "bus.dbc", DBC.encode())
    assert st == 200, "replaced"
    # the web page of a database saved in its place: refused, the attached file stays
    st, out = put_db(admin, LAB, "bus.dbc", b"<!DOCTYPE html>\n<html>bus.dbc</html>\n")
    assert st == 400 and out["reason"] == "bad-database", (st, out)
    st, out = admin.get(f"/buses/{LAB}/databases")
    assert [(d["name"], d["loaded"], d["messages"]) for d in out["databases"]] == [
        ("bus.dbc", True, 6)], out
    st, out = put_db(admin, LAB, "spare.dbc", DBC.encode(), "?attach=false")
    assert st == 201 and out["database"]["attached"] is False, out
    names = {d["name"]: d["attached"] for d in viewer.get(f"/buses/{LAB}/databases")[1][
        "databases"]}
    assert names == {"bus.dbc": True, "spare.dbc": False}, names
    st, out = admin.delete(f"/buses/{LAB}/databases/spare.dbc")
    assert st == 200 and out["deleted"] == "spare.dbc", out
    assert admin.delete(f"/buses/{LAB}/databases/spare.dbc")[0] == 404
    adm_b = signed_in(base, "admin")
    ui_adm = Api(base, browser=adm_b)
    st, out = ui_adm.call("PUT", f"/buses/{PEER}/databases/peer.dbc", raw=DBC.encode(),
                          headers=RAW)
    assert st == 201 and out["database"]["nodes"] == ["SIM", "DUT", "GW"], out
    ui_op = Api(base, browser=signed_in(base, "op"))
    st, out = ui_op.call("PUT", f"/buses/{PEER}/databases/x.dbc", raw=DBC.encode(), headers=RAW)
    assert st == 403 and out == "Forbidden: requires the admin role.", out
    print("databases: stored by admins (their own 16 MB limit), attached and decoded at once, "
          "replaced, kept unattached, removed; no database, a bad name, too large: refused  OK")

    # ---------------------------------------------------------------- signals
    st, out = operator.post(f"/buses/{PEER}/send", {"id": "100", "data": "05F401010000002A"})
    assert st == 200 and out["results"][0]["result"] == "sent", out
    until(lambda: ("Fast", "Speed") in values(viewer, LAB), 10, "Fast decoded at lab")
    v = values(viewer, LAB)
    assert v[("Fast", "Speed")]["value"] == 50.0 and v[("Fast", "Speed")]["unit"] == "km/h", v
    assert v[("Fast", "Mode")]["text"] == "Eco" and v[("Fast", "Counter")]["raw"] == 5, v
    st, h = viewer.get(f"/buses/{LAB}/signals/history?message=Fast&signal=Speed")
    assert st == 200 and h["values"] == [50.0] and len(h["t_ms"]) == 1, h
    st, out = viewer.get(f"/buses/{LAB}/signals/history?message=Fast&signal=Nope")
    assert st == 400 and out["reason"] == "unknown-signal", out
    st, d = viewer.get(f"/buses/{LAB}/signals/decode?id=101&data=3C14000000000000")
    assert st == 200 and d["message"] == "Medium", d
    sig = {s["name"]: s for s in d["signals"]}
    assert sig["Temp"]["value"] == 20 and sig["Level"]["value"] == 10.0, sig
    st, d = viewer.get(f"/buses/{LAB}/signals/decode?id=555&data=00")
    assert st == 200 and d["message"] is None, d
    assert viewer.get(f"/buses/{LAB}/signals/decode?id=zz&data=00")[0] == 400
    st, defs = viewer.get(f"/buses/{PEER}/signals/messages")
    fast = next(m for m in defs["messages"] if m["name"] == "Fast")
    speed = next(s for s in fast["signals"] if s["name"] == "Speed")
    assert speed["start"] == 50.0 and speed["maximum"] == 6553.5 and fast["cycle_ms"] == 20, speed
    assert next(s for s in fast["signals"] if s["name"] == "Mode")["choices"]["2"] == "Sport"
    # by signal values, from peer (its own database)
    assert viewer.post(f"/buses/{PEER}/signals/send", {"message": "Fast"})[0] == 403
    st, out = operator.post(f"/buses/{PEER}/signals/send", {"message": "Fast",
                                                            "values": {"Speed": 12.3,
                                                                       "Mode": "Sport"}})
    assert st == 200 and out["result"] == "sent" and out["can_id"] == "100", out
    until(lambda: values(viewer, LAB)[("Fast", "Speed")]["value"] == 12.3, 10, "12.3 at lab")
    assert values(viewer, LAB)[("Fast", "Mode")]["text"] == "Sport"
    for bad, reason in (({"message": "Fast", "values": {"Speed": 99999}}, "bad-value"),
                        # (a value whose raw value is no finite number, an integer past
                        # a float's range: refused, not a 500)
                        ({"message": "Fast", "values": {"Speed": 1e308}}, "bad-value"),
                        ({"message": "Fast", "values": {"Speed": 10 ** 400}}, "bad-value"),
                        ({"message": "Nope"}, "unknown-message"),
                        ({"message": "Fast", "values": {"Nope": 1}}, "unknown-signal")):
        st, out = operator.post(f"/buses/{PEER}/signals/send", bad)
        assert st == 400 and out["reason"] == reason, (bad, st, out)
    assert operator.post(f"/buses/{PEER}/signals/send", {"message": "Fast", "x": 1})[0] == 400
    # with a rolling counter and a CRC (a live change of the bus's settings)
    st, out = admin.patch(f"/buses/{PEER}", {"signals": {"e2e": [
        {"message": "Fast", "counter": "Counter", "checksum": "Crc",
         "method": "crc8_sae_j1850"}]}})
    assert st == 200 and out["changed"] is True, out
    seen = []
    for _ in range(3):
        st, out = operator.post(f"/buses/{PEER}/signals/send", {"message": "Fast"})
        assert st == 200 and out["result"] == "sent", out
        seen.append(bytes.fromhex(out["data"]))
    assert [b[0] & 0x0F for b in seen] == [0, 1, 2], [b.hex() for b in seen]
    assert all(b[7] for b in seen) and len({b[7] for b in seen}) == 3, "the CRC follows"
    print("signals: decoded values with units and names, history, one frame decoded, the "
          "messages' start values; sent by signal values with counter and CRC; refusals  OK")

    # ---------------------------------------------------------------- rest-bus simulation
    st, rb = viewer.get(f"/buses/{PEER}/restbus")
    assert st == 200 and rb["running"] is False and rb["bus_running"] is True, rb
    assert {n["name"]: n["messages"] for n in rb["available"]} == {"SIM": 5, "DUT": 1, "GW": 0}
    assert viewer.post(f"/buses/{PEER}/restbus/start", {"nodes": ["SIM"]})[0] == 403
    st, out = operator.post(f"/buses/{PEER}/restbus/start", {"nodes": ["NOPE"]})
    assert st == 400 and out["reason"] == "unknown-node", out
    st, rb = ui_op.post(f"/buses/{PEER}/restbus/start", {"nodes": ["SIM"]})
    assert st == 200 and rb["running"] is True and rb["user"] == "op", rb
    assert [k["message"] for k in rb["skipped"]] == ["Wide"], rb["skipped"]   # (not allowed)
    st, again = operator.post(f"/buses/{PEER}/restbus/start", {"nodes": ["SIM"]})
    assert st == 409 and again["reason"] == "running", again
    t0 = values(viewer, LAB)[("Medium", "Temp")]["ts"] if ("Medium", "Temp") in values(
        viewer, LAB) else "0"
    until(lambda: values(viewer, LAB).get(("Medium", "Temp"), {}).get("ts", "0") != t0, 10,
          "the simulated Medium at lab")
    st, out = ui_op.put(f"/buses/{PEER}/restbus/values", {"message": "Fast", "signal": "Speed",
                                                           "value": 77})
    assert st == 200, out
    until(lambda: values(viewer, LAB)[("Fast", "Speed")]["value"] == 77, 10, "77 at lab")
    st, out = operator.put(f"/buses/{PEER}/restbus/values", {"message": "Fast",
                                                             "signal": "Speed", "value": 1e9})
    assert st == 400 and out["reason"] == "bad-value", out
    for huge in (10 ** 400, -(10 ** 400)):     # (an integer past a float's range: not a 500)
        st, out = operator.put(f"/buses/{PEER}/restbus/values", {"message": "Fast",
                                                                 "signal": "Speed",
                                                                 "value": huge})
        assert st == 400 and out["reason"] == "bad-value" and "(401 digits)" in out["detail"], out
    st, out = operator.post(f"/buses/{PEER}/restbus/send", {"message": "Event"})
    assert st == 200 and out["result"] == "queued", out
    until(lambda: ("Event", "Code") in values(viewer, LAB), 10, "the event message at lab")
    st, out = operator.post(f"/buses/{PEER}/restbus/reset")
    assert st == 200, out
    until(lambda: values(viewer, LAB)[("Fast", "Speed")]["value"] == 50.0, 10, "start again")
    view_b = signed_in(base, "view")
    st, _h, head = view_b.get(f"/api/can/buses/{PEER}/header")
    assert "The rest-bus simulation plays SIM (started by op)" in head, head
    st, out = operator.post(f"/buses/{PEER}/restbus/stop")
    assert st == 200 and out["running"] is False and out["stopped"] is True, out
    assert "can_restbus_start peer" in srv.output() and "by op" in srv.output()
    print("rest-bus simulation: node SIM played as the person, a message it may not send "
          "left out, live values reach the other bus, an event message on demand, reset, "
          "stop  OK")

    # ---------------------------------------------------------------- alerts
    st, out = admin.patch(f"/buses/{LAB}", {"alerts": {"enabled": True, "rules": [
        {"name": "ECU 7AB missing", "kind": "id_missing", "can_id": "7AB", "periods": 1,
         "period_ms": 200}]}})
    assert st == 200 and out["changed"] is True, out
    until(lambda: (viewer.get(f"/buses/{LAB}/status")[1].get("alerts") or {}).get("active"),
          15, "the alert raised")
    st, _h, head = view_b.get(f"/api/can/buses/{LAB}/header")
    assert "Alert: ECU 7AB missing" in head, head
    assert "alert raised" in srv.output()
    st, out = admin.patch(f"/buses/{LAB}", {"alerts": {"enabled": False}})
    until(lambda: "alerts" not in viewer.get(f"/buses/{LAB}/status")[1], 10, "alerts off")
    print("alerts: switched on live, a missing identifier raises the rule, status and header "
          "say so, off again  OK")

    # ---------------------------------------------------------------- MQTT secrets
    mq = {"enabled": True, "host": "127.0.0.1", "port": free_port(), "base_topic": "lab/can",
          "password": "s3cret-pw", "client_key_password": "k3y-pw"}
    st, out = admin.patch(f"/buses/{LAB}", {"mqtt": mq})
    assert st == 200 and out["mqtt"]["password"] == "********", out["mqtt"]
    assert out["mqtt"]["client_key_password"] == "********"
    def stored() -> dict:
        return srv.live_config(adm_b)["can_buses"][0]["mqtt"]  # (live: ser2netweb/live.py)

    assert stored()["password"] == "s3cret-pw" and stored()["client_key_password"] == "k3y-pw"
    for api in (viewer, operator, admin, ui_adm):
        st, got = api.get(f"/buses/{LAB}")
        assert got["mqtt"]["password"] == "********" and "s3cret" not in str(got), api.prefix
        st, lst = api.get("/buses")
        assert "s3cret" not in str(lst) and "k3y-pw" not in str(lst)
    def connection() -> dict:
        return (viewer.get(f"/buses/{LAB}/status")[1].get("mqtt") or {}).get("connection", {})

    if need("paho.mqtt.client", what="the CAN MQTT bridge connecting (the secrets are "
                                     "checked all the same)"):
        until(lambda: connection().get("state") in ("connecting", "down"), 15,
              "the MQTT bridge")
    else:   # (the bridge is there and says why it is off)
        until(lambda: connection().get("state") == "off" and "paho-mqtt is not installed" in
              str(connection().get("error")), 15, "the MQTT bridge saying paho-mqtt is missing")
    st, out = admin.patch(f"/buses/{LAB}", {"mqtt": {"password": "", "base_topic": "lab/x"}})
    assert st == 200 and stored()["password"] == "s3cret-pw", "blank keeps it"
    st, whole = admin.get(f"/buses/{LAB}")
    whole.pop("status")
    st, out = admin.put(f"/buses/{LAB}", whole)
    assert st == 200 and stored()["password"] == "s3cret-pw", "the mask sent back keeps it"
    assert stored()["client_key_password"] == "k3y-pw"
    st, _h, form = adm_b.get(f"/can/{LAB}/edit")
    assert "s3cret" not in form and "k3y-pw" not in form and "Remove the stored password" in form
    st, out = admin.patch(f"/buses/{LAB}", {"mqtt": {"password": None}})
    assert st == 200 and stored()["password"] == "" and "password" in out["mqtt"], out
    assert stored()["client_key_password"] == "k3y-pw"
    st, out = admin.patch(f"/buses/{LAB}", {"mqtt": {"enabled": False}})
    until(lambda: "mqtt" not in viewer.get(f"/buses/{LAB}/status")[1], 10, "MQTT off")
    print("MQTT: secrets masked in every answer, kept by blank or masked values, removed by "
          "null, never in the form; the bridge follows the setting  OK")


def main() -> None:
    test_signals()
    print("\nPASS: a CAN bus's databases, signals, simulation, alerts and MQTT settings")


if __name__ == "__main__":
    main()
