"""The CAN buses' pages of the web UI (ser2netweb/web/routes/can_pages.py) on a real server
with simulated buses (tests/_can_server.py: "lab" and "peer" take part on one simulated
bus, "quiet" listens on it, "off" is switched off).

  * /can: the buses with their state, adapter, bit rate, mode, traffic and error state;
    the buttons a role gets (a viewer none, an operator start / stop / restart, an admin
    also edit and delete, and "+ Add CAN bus"); a server without buses says what a CAN
    bus is and that the adapter must be plugged in;
  * /can/{id}: the tabs a role gets (a viewer: trace, identifiers, signals, recording,
    diagnosis, bit timing, clients; an operator also transmit, replay, simulation and tools;
    settings for admins,
    and for operators where the bus allows it; lending only on a bus that lends), the
    stream's address under the page's base path, the
    "connect from your PC" lines with the bus's name (vcan0 made with the CAN FD MTU;
    Wireshark live on Windows through cmd with its full path, and on Linux; the pcapng
    service's lines for both, through Wireshark's stdin), a link to the access tokens;
  * the polled fragments (the table, the header, the clients) answer 204 while the
    browser has them; the header shows a lock with its holder and note;
  * /can/new and /can/{id}/edit: admins only; a new bus has the listen-only / take-part
    choice open (required, none ticked); the stored one is ticked when editing;
  * the download of the ring buffer: candump, ASC, CSV, TRC and pcapng read back by
    ser2netweb.can.formats with the frames sent; another format 400, a stopped bus 409,
    an unknown bus 404;
  * the lending calls of the bus page: GET for every role (with the server's time and why
    it can't be lent), take and give back for operators, a refusal with its reason (in
    Turkish for a Turkish page);
  * polls are not written to the request log; a viewer's page is not offered changes.

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/test_can_pages.py
"""
from __future__ import annotations

import html
import io
import json
import re
import sys

from _can_server import LAB, OFF, PEER, PW, QUIET, Api, config, running, signed_in, until
from _server import Browser, Server, free_port

from ser2netweb.can import formats
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.lend import WINDOWS_ROUTE


def tabs(page: str) -> list[str]:
    return re.findall(r'role="tab"[^>]*data-tab="(\w+)"', page)


def get(b: Browser, path: str, **headers: str) -> tuple[int, dict, str]:
    import urllib.request
    st, h, body = b._open(urllib.request.Request(b.base + path, headers=headers))
    return st, h, body.decode("utf-8", "replace")


def form_keys(page: str) -> dict[str, str]:
    """data-k -> data-t of the form's fields."""
    out = {}
    for tag in re.findall(r"<(?:input|select|textarea)\b[^>]*>", page):
        k = re.search(r'data-k="([^"]+)"', tag)
        if k:
            out[k.group(1)] = re.search(r'data-t="([^"]+)"', tag).group(1)
    return out


def test_pages() -> None:
    cfg = config()
    cfg["can_buses"][0]["notes"] = "Bench 2 <b>not bold</b>"
    port = free_port()
    cfg["can_buses"][0]["services"] = {"pcap": {"enabled": True, "port": port}}
    with Server(cfg) as srv:
        try:
            _pages(srv, port)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-4000:])
            raise


def _pages(srv: Server, pcap_port: int) -> None:
    base = srv.base
    admin, op, view = (signed_in(base, u) for u in ("admin", "op", "view"))
    adm = Api(base, browser=admin)
    for bid in (LAB, PEER, QUIET):
        running(adm, bid)

    # ---------------------------------------------------------------- the list
    for who, b in (("view", view), ("op", op), ("admin", admin)):
        st, _h, page = b.get("/can")
        assert st == 200 and 'id="can-buses"' in page and "/static/can.js?v=" in page, (who, st)
        assert ("+ Add CAN bus" in page) == (who == "admin"), who
        st, _h, table = b.get("/api/can/table")
        assert st == 200 and "lab" in table and "simulated bus" in table, table[:500]
        actions = re.findall(r'data-can-action="(\w+)"', table)
        if who == "view":
            assert not actions, actions
        elif who == "op":
            assert set(actions) == {"stop", "restart", "start"}, actions
        else:
            assert set(actions) == {"stop", "restart", "start", "delete"}, actions
        assert ("/can/" + LAB + "/edit" in table) == (who == "admin"), who
    assert 'state-running' in table and "takes part" in table and "listens only" in table
    assert "125 kbit/s" in table and "error active" in table and "TEC 0" in table
    print("/can: buses with state, adapter, bit rate, mode, error state; buttons by role  OK")

    # ---------------------------------------------------------------- one bus
    st, _h, page = view.get(f"/can/{LAB}")
    assert st == 200 and tabs(page) == ["trace", "ids", "signals", "recording", "diagnosis",
                                        "bittiming", "clients"], tabs(page)
    assert f'data-stream="/api/v1/can/buses/{LAB}/stream"' in page
    assert "/static/can-trace.js?v=" in page and "<script>" not in page
    assert "ser2netweb-can dump lab" in page and 'href="/settings#access-tokens"' in page
    shown = html.unescape(page)
    for line in ("sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up",
                 "ser2netweb-can attach lab --vcan vcan0",
                 "cmd /c 'ser2netweb-can pcap lab | \"C:\\Program Files\\Wireshark\\"
                 "Wireshark.exe\" -k -i -'",
                 "ser2netweb-can pcap lab | wireshark -k -i -",
                 f"cmd /c 'ncat 127.0.0.1 {pcap_port} | \"C:\\Program Files\\Wireshark\\"
                 "Wireshark.exe\" -k -i -'",
                 f"nc 127.0.0.1 {pcap_port} | wireshark -k -i -"):
        assert f">{line}</code>" in shown, line
    assert "Bench 2 &lt;b&gt;not bold&lt;/b&gt;" in page, "notes are text"
    assert "data-can-send" not in page and 'data-can-action="stop"' not in page
    st, _h, page = op.get(f"/can/{LAB}")   # (lab: operators may change the bit timing)
    assert tabs(page) == ["trace", "ids", "signals", "recording", "transmit", "replay",
                          "simulation", "tools", "diagnosis", "bittiming", "settings",
                          "clients"], tabs(page)
    assert "ser2netweb-can send lab 123#DEADBEEF" in page
    assert 'id="bus-identify"' not in page, "a simulated adapter has no LED to blink"
    st, _h, page = op.get(f"/can/{PEER}")
    assert tabs(page) == ["trace", "ids", "signals", "recording", "transmit", "replay",
                          "simulation", "tools", "diagnosis", "bittiming",
                          "clients"], tabs(page)
    st, _h, page = admin.get(f"/can/{PEER}")
    assert tabs(page) == ["trace", "ids", "signals", "recording", "transmit", "replay",
                          "simulation", "tools", "diagnosis", "bittiming", "settings",
                          "clients"], tabs(page)
    assert f'href="/can/{PEER}/edit"' in page
    st, _h, page = op.get(f"/can/{QUIET}")
    assert "The adapter only listens: it can’t send." in page, "transmit tab says why"
    st, _h, page = view.get("/can/nosuchbus")
    assert st == 404 and "No such CAN bus" in page
    print("/can/{id}: tabs by role and bus, stream address, PC commands, notes as text  OK")

    # ---------------------------------------------------------------- fragments
    for path in (f"/api/can/buses/{LAB}/header", f"/api/can/buses/{LAB}/clients"):
        st, h, body = get(view, path)
        assert st == 200 and h.get("X-Content-Hash"), (path, st)
        st2, h2, _ = get(view, path, **{"X-Content-Hash": h["X-Content-Hash"]})
        if st2 != 204:   # (a counter moved meanwhile: the next one is the same)
            st2, _h, _ = get(view, path, **{"X-Content-Hash": h2["X-Content-Hash"]})
        assert st2 == 204, (path, st2)
    st, body = Api(base, browser=op).post(f"/buses/{LAB}/lock", {"kinds": ["tx"], "minutes": 5,
                                                                  "note": "flashing <ECU>"})
    assert st == 200, body
    st, _h, head = view.get(f"/api/can/buses/{LAB}/header")
    assert "op holds the transmit lock" in head and "5 more minutes" in head, head
    assert "flashing &lt;ECU&gt;" in head
    assert Api(base, browser=op).delete(f"/buses/{LAB}/lock")[0] == 200
    st, _h, clients = view.get(f"/api/can/buses/{LAB}/clients")
    assert "socketcand" in clients and "Clients on the bus" in clients
    assert view.get("/api/can/buses/nosuchbus/header")[0] == 404
    print("fragments: 204 while unchanged; the header names a lock's holder and note  OK")

    # ---------------------------------------------------------------- the form
    assert op.get("/can/new")[2].strip() == "Forbidden: requires the admin role."
    assert op.get(f"/can/{LAB}/edit")[0] == 403
    st, _h, new = admin.get("/can/new")
    assert st == 200 and 'data-can-form="new"' in new
    radios = re.findall(r'<input type="radio" name="bus.listen_only"[^>]*>', new)
    assert len(radios) == 2 and all("required" in r and "checked" not in r for r in radios), radios
    st, _h, edit = admin.get(f"/can/{LAB}/edit")
    radios = re.findall(r'<input type="radio" name="bus.listen_only"[^>]*>', edit)
    assert [("checked" in r) for r in radios] == [False, True], radios   # lab takes part
    keys = form_keys(edit)
    stored = CanBusConfig.from_dict(adm.get(f"/buses/{LAB}")[1]).to_dict()
    kinds = {bool: "bool", int: "int", float: "float", list: "list", str: "text"}
    for k, t in keys.items():
        value = stored
        for part in k.split("."):
            assert isinstance(value, dict) and part in value, f"the form's {k} is not a bus setting"
            value = value[part]
        assert kinds[type(value)] == t, f"{k}: {t} for a {type(value).__name__}"
    for must in ("name", "enabled", "adapter.backend", "adapter.channel", "bus.bitrate", "bus.fd",
                 "bus.data_bitrate", "bus.listen_only", "bus.restart_ms", "bus.sample_point",
                 "bus.sjw", "bus.tq", "tx.enabled", "tx.allow_ids", "tx.rate_limit",
                 "tx.operators_may_configure", "services.socketcand.enabled",
                 "services.slcan.port", "services.cannelloni.peer", "services.pcap.port",
                 "lend.enabled", "lend.max_minutes", "record.ring_frames",
                 "signals.history", "signals.simulate", "signals.autostart", "alerts.enabled",
                 "alerts.max_per_minute", "mqtt.enabled", "mqtt.host", "mqtt.password",
                 "mqtt.client_key_password", "mqtt.payload_format", "mqtt.commands"):
        assert must in keys, f"the form has no {must}"
    print("form: admins only; the take-part choice is open for a new bus; every field is a "
          "bus setting of its type  OK")

    # ---------------------------------------------------------------- the download
    peer = Api(base, browser=op)
    sent = [{"id": "1A1", "data": "DEADBEEF"}, {"id": "18DA00F1x", "data": "0102"},
            {"id": "1A2", "rtr": True, "len": 4}]
    st, out = peer.post(f"/buses/{PEER}/send", sent)
    assert st == 200 and out["summary"] == {"sent": 3}, out
    until(lambda: adm.get(f"/buses/{LAB}/status")[1]["totals"]["rx"] >= 3, 10, "frames at lab")
    for fmt in ("candump", "asc", "csv", "trc", "pcapng"):
        st, h, data = view.get(f"/api/can/buses/{LAB}/export?format={fmt}", raw=True)
        assert st == 200, (fmt, st, data[:200])
        assert h.get("Content-Disposition", "").startswith('attachment; filename="lab-'), h
        recs = formats.read_frames(io.BytesIO(data), fmt)
        ids = [r.frame.can_id for r in recs]
        assert 0x1A1 in ids and (0x80000000 | 0x18DA00F1) in ids, (fmt, ids)
    st, h, data = view.get(f"/api/can/buses/{LAB}/export?format=candump&limit=1", raw=True)
    assert data.decode().count("\n") == 1, data
    assert view.get(f"/api/can/buses/{LAB}/export?format=blf")[0] == 400
    assert view.get(f"/api/can/buses/{OFF}/export?format=csv")[0] == 409
    assert view.get("/api/can/buses/nosuchbus/export")[0] == 404
    print("download: the ring's frames as candump, ASC, CSV, TRC and pcapng, read back  OK")

    # ---------------------------------------------------------------- lending
    st, out = Api(base, browser=view).get(f"/buses/{LAB}/lend")
    assert st == 200 and out["enabled"] is False and isinstance(out["server_time"], float), out
    assert out["problem"] == "The adapter can’t be lent: " + (
        WINDOWS_ROUTE if not sys.platform.startswith("linux") else
        "Lending is off for this CAN bus (lend.enabled).") and out["lease"] is None, out
    st, out = Api(base, browser=view).post(f"/buses/{LAB}/lend", {"minutes": 5})
    assert st == 403 and out == "Forbidden: requires the operator role.", out
    st, out = peer.post(f"/buses/{LAB}/lend", {"minutes": 5})
    assert st == 409 and out["detail"].startswith("The adapter can’t be lent: "), out
    st, out = peer.delete(f"/buses/{LAB}/lend")
    assert st == 200 and out["changed"] is False, out
    tr = Browser(base)
    tr.get("/lang/tr")
    tr.login("op", PW)
    st, out = Api(base, browser=tr).post(f"/buses/{LAB}/lend", {})
    assert st == 409 and out["detail"].startswith("Adaptör ödünç verilemiyor: "), out
    st, out = Api(base, browser=tr).get(f"/buses/{LAB}/lend")
    assert out["problem"].startswith("Adaptör ödünç verilemiyor: "), out
    st, _h, page = tr.get(f"/can/{LAB}")
    assert ">Kimlikler<" in page and "data-can-i18n=" in page, "the page in Turkish"
    texts = json.loads(html.unescape(re.search(r'data-can-i18n="([^"]*)"', page).group(1)))
    assert texts["tr_live"] == "canlı" and texts["tr_lost"][1].startswith("{0} çerçeve"), texts
    print("lending from the page: read by all, operators take / give back, refusals in the "
          "page's language; the scripts' texts in Turkish  OK")

    # ---------------------------------------------------------------- the request log
    for _ in range(2):
        view.get("/api/can/table")
        view.get(f"/api/can/buses/{LAB}/header")
    log = srv.output()
    assert "GET /api/can/table" not in log and f"GET /api/can/buses/{LAB}/header" not in log
    assert f"GET /can/{LAB} -> 200" in log, "pages are logged"
    print("the pages' polls stay out of the request log  OK")


def main() -> None:
    test_pages()
    print("\nPASS: the CAN pages")


if __name__ == "__main__":
    main()
