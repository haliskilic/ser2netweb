"""The CAN buses' pages of the web UI (ser2netweb/web/routes/can_pages.py) on a real server
with simulated buses (tests/_can_server.py: "lab" and "peer" take part on one simulated
bus, "quiet" listens on it, "off" is switched off).

  * /can: the buses with their state, adapter, bit rate, mode, traffic and error state;
    the buttons a role gets (a viewer none, an operator start / stop / restart, an admin
    also edit and delete, and "Add CAN bus"; 3.11.0: restart, edit and delete in the row's
    More menu); a server without buses says what a CAN bus is and that the adapter must be
    plugged in;
  * (3.12.0) tx.burst_ms through REST and the form's calls: a PATCH without it keeps it, a
    PUT without it gives the default, 0 to 50 else 400; in the folded transmission
    settings with its bounds;
  * /can/{id}: the tabs a role gets (a viewer: trace, identifiers, signals, recording,
    diagnosis, bit timing, clients, history, log; an operator also transmit, replay,
    simulation and tools;
    settings for admins,
    and for operators where the bus allows it; lending only on a bus that lends; the Bit
    timing tab's "Apply while the bus runs" for those, "Apply and start the bus afresh" for
    admins), the
    stream's address under the page's base path, the
    "connect from your PC" lines with the bus's name (vcan0 made with the CAN FD MTU;
    Wireshark live on Windows through cmd with its full path, and on Linux; the pcapng
    service's lines for both, through Wireshark's stdin), a link to the access tokens;
  * the polled fragments (the table, the header, the clients, the log) answer 204 while the
    browser has them; the header shows a lock with its holder and note;
  * the Log tab (3.8.0): the bus's log file (logs/can/<id>.log) for every role, newest
    first, its last 1000 lines at most, escaped; an unknown bus 404; in Turkish "Günlük";
  * /can/new and /can/{id}/edit: admins only; a new bus has the listen-only / take-part
    choice open (required, none ticked); the stored one is ticked when editing; the
    driver-test modes and TDC in the form and the Settings tab, greyed out with the reason
    where the adapter lacks them (unless on; TDC also where a Linux interface reports no
    TDC limits), the TDC values under CAN FD; the transmit form's DLC of 9..15; can.js's
    offerModes greys out an adapter's lacking modes when it is picked (run with node);
  * the Trace tab's Save what is shown (candump) writes the lines the server's candump
    writes, a remote request's raw DLC too (node);
  * the download of the ring buffer: candump, ASC, CSV, TRC and pcapng read back by
    ser2netweb.can.formats with the frames sent; another format 400, a stopped bus 409,
    an unknown bus 404;
  * the lending calls of the bus page: GET for every role (with the server's time and why
    it can't be lent), take and give back for operators, a refusal with its reason (in
    Turkish for a Turkish page);
  * polls are not written to the request log; a viewer's page is not offered changes;
  * the address the "connect from your PC" lines name: a service's own bind address, or
    for one on every interface the host the page came to (an IPv6 one in brackets).

It binds 127.0.0.1: run it inside a network namespace locally.

Run: python3 tests/can/test_can_pages.py
"""
from __future__ import annotations

import html
import io
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_server import (ADMIN_T, LAB, OFF, PEER, PW, QUIET, Api, config, running,
                               signed_in, until)
from tests._server import Browser, Server, free_port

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
        assert ('id="add-can-bus"' in page and ">Add CAN bus</a>" in page) == (who == "admin"), who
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
        # (3.11.0) the state action and Open on the row, the rest in its More menu
        assert (f'id="cb-{LAB}-more"' in table) == (who != "view"), who
        assert re.search(rf'<button type="button" role="menuitem" [^>]*id="cb-{LAB}-restart"', table) \
            if who != "view" else f"cb-{LAB}-restart" not in table, who
    assert 'state-running' in table and "takes part" in table and "listens only" in table
    assert "125 kbit/s" in table and "error active" in table and "TEC 0" in table
    print("/can: buses with state, adapter, bit rate, mode, error state; buttons by role  OK")

    # ---------------------------------------------------------------- one bus
    st, _h, page = view.get(f"/can/{LAB}")
    # (3.10.0: in four groups — Live, Record, Sending, Setup)
    assert st == 200 and tabs(page) == ["trace", "ids", "signals", "recording", "history", "log",
                                        "bittiming", "diagnosis", "clients"], tabs(page)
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
    assert 'id="bt-apply"' not in page and 'id="bt-save"' not in page
    st, _h, page = op.get(f"/can/{LAB}")   # (lab: operators may change the bit timing)
    assert tabs(page) == ["trace", "ids", "signals", "recording", "replay", "history", "log",
                          "transmit", "simulation", "tools", "settings", "bittiming",
                          "diagnosis", "clients"], tabs(page)
    # the Bit timing tab: set on the running bus (operators where it allows it), not the
    # admins' apply that starts the bus afresh
    assert ">Apply while the bus runs</button>" in page and 'id="bt-save"' not in page
    assert "Apply and start the bus afresh" not in page
    assert "ser2netweb-can send lab 123#DEADBEEF" in page
    assert 'id="bus-identify"' not in page, "a simulated adapter has no LED to blink"
    st, _h, page = op.get(f"/can/{PEER}")
    assert tabs(page) == ["trace", "ids", "signals", "recording", "replay", "history", "log",
                          "transmit", "simulation", "tools", "bittiming", "diagnosis",
                          "clients"], tabs(page)
    assert 'id="bt-apply"' not in page and 'id="bt-save"' not in page
    st, _h, page = admin.get(f"/can/{PEER}")
    assert tabs(page) == ["trace", "ids", "signals", "recording", "replay", "history", "log",
                          "transmit", "simulation", "tools", "settings", "bittiming",
                          "diagnosis", "clients"], tabs(page)
    assert f'href="/can/{PEER}/edit"' in page
    assert ">Apply while the bus runs</button>" in page
    assert ">Apply and start the bus afresh</button>" in page
    st, _h, page = op.get(f"/can/{QUIET}")
    assert "The adapter only listens: it can’t send." in page, "transmit tab says why"
    st, _h, page = view.get("/can/nosuchbus")
    assert st == 404 and "No such CAN bus" in page
    print("/can/{id}: tabs by role and bus, stream address, PC commands, notes as text  OK")

    # ---------------------------------------------------------------- fragments
    for path in (f"/api/can/buses/{LAB}/header", f"/api/can/buses/{LAB}/clients",
                 f"/api/can/buses/{LAB}/log"):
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

    # ---------------------------------------------------------------- the Log tab
    log_file = os.path.join(srv.data, "logs", "can", f"{LAB}.log")
    with open(log_file, "a", encoding="utf-8") as fh:
        for i in range(1200):
            fh.write(f"2026-12-20 10:00:00 log-tab line {i:04d} <b>x</b>\n")
    for who, b in (("view", view), ("op", op), ("admin", admin)):
        st, _h, body = b.get(f"/api/can/buses/{LAB}/log")
        assert st == 200 and '<pre class="logbox">' in body, (who, st, body[:300])
        lines = body.split('<pre class="logbox">')[1].split("</pre>")[0].splitlines()
        # exactly the last 1000 lines of the file (1200 written last), the newest first
        assert len(lines) == 1000, len(lines)
        assert [re.search(r"log-tab line (\d{4})", ln).group(1) for ln in lines] == \
            [f"{i:04d}" for i in range(1199, 199, -1)], (lines[:2], lines[-2:])
        assert all(ln.endswith(" &lt;b&gt;x&lt;/b&gt;") for ln in lines), "escaped"
        assert 'hx-target="#can-log"' in body and "persists across restarts" in body
    assert view.get("/api/can/buses/nosuchbus/log")[0] == 404
    st, _h, page = view.get(f"/can/{LAB}")
    assert f'hx-get="/api/can/buses/{LAB}/log" hx-trigger="every 5s, refreshTab"' in page
    print("Log tab: the bus's log for every role, newest first, the last 1000 lines, "
          "escaped; 404 for an unknown bus  OK")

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
                 "mqtt.client_key_password", "mqtt.payload_format", "mqtt.commands",
                 "bus.one_shot", "bus.cc_len8_dlc", "bus.loopback", "bus.presume_ack",
                 "bus.triple_sampling", "bus.fd_non_iso", "bus.tdc_mode", "bus.tdcv",
                 "bus.tdco", "bus.tdcf", "tx.window", "tx.burst_ms"):
        assert must in keys, f"the form has no {must}"
    print("form: admins only; the take-part choice is open for a new bus; every field is a "
          "bus setting of its type  OK")
    test_modes_in_the_forms(admin, adm, edit)
    test_burst_setting(base, admin, adm)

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
    assert 'data-tab="log">Günlük</button>' in page, "the Log tab in Turkish"
    texts = json.loads(html.unescape(re.search(r'data-can-i18n="([^"]*)"', page).group(1)))
    assert texts["tr_live"] == "canlı" and texts["tr_lost"][1].startswith("{0} çerçeve"), texts
    print("lending from the page: read by all, operators take / give back, refusals in the "
          "page's language; the scripts' texts in Turkish  OK")

    # ---------------------------------------------------------------- the request log
    for _ in range(2):
        view.get("/api/can/table")
        view.get(f"/api/can/buses/{LAB}/header")
        view.get(f"/api/can/buses/{LAB}/log")
    log = srv.output()
    assert "GET /api/can/table" not in log and f"GET /api/can/buses/{LAB}/header" not in log
    assert f"GET /api/can/buses/{LAB}/log" not in log
    assert f"GET /can/{LAB} -> 200" in log, "pages are logged"
    print("the pages' polls stay out of the request log  OK")


def test_burst_setting(base: str, admin: Browser, adm: Api) -> None:
    """(3.12.0) tx.burst_ms through the REST API and the form's calls: 8 on a bus stored
    without it; a PATCH without it (the form of an older page, a cluster peer's) keeps it,
    a PUT without it gives the default as for every transmission setting; 0 to 50, else
    400 and nothing changed; in the form's folded transmission settings with its bounds."""
    rest = Api(base, token=ADMIN_T)
    st, b = rest.get(f"/buses/{OFF}")
    assert st == 200 and b["tx"]["burst_ms"] == 8, (st, b.get("tx"))
    st, b = rest.patch(f"/buses/{OFF}", {"tx": {"burst_ms": 20}})
    assert st == 200 and b["tx"]["burst_ms"] == 20, (st, b)
    st, b = adm.patch(f"/buses/{OFF}", {"tx": {"window": 5, "max_age_ms": 5000}})
    assert st == 200 and (b["tx"]["burst_ms"], b["tx"]["window"]) == (20, 5), (st, b)
    body = {k: v for k, v in b.items()
            if k not in ("status", "live_change", "saved", "changed", "warnings")}
    del body["tx"]["burst_ms"]
    st, b = rest.put(f"/buses/{OFF}", body)
    assert st == 200 and (b["tx"]["burst_ms"], b["tx"]["window"]) == (8, 5), (st, b)
    for call, value in ((rest.patch, 51), (rest.patch, -1), (adm.patch, 99)):
        st, out = call(f"/buses/{OFF}", {"tx": {"burst_ms": value}})
        assert st == 400 and "tx.burst_ms must be between 0 and 50" in out["detail"], (st, out)
    st, b = rest.put(f"/buses/{OFF}", {**body, "tx": {**body["tx"], "burst_ms": 60}})
    assert st == 400, (st, b)
    assert rest.get(f"/buses/{OFF}")[1]["tx"]["burst_ms"] == 8, "nothing changed"
    st, b = rest.patch(f"/buses/{OFF}", {"tx": {"burst_ms": 0, "window": 4}})
    assert st == 200 and b["tx"]["burst_ms"] == 0, (st, b)
    st, _h, page = admin.get(f"/can/{OFF}/edit")
    tag = re.search(r'<input type="number" name="tx.burst_ms"[^>]*>', page).group(0)
    assert 'value="0"' in tag and 'min="0"' in tag and 'max="50"' in tag, tag
    fold = page[page.index("More transmission settings"):page.index('id="cf-services"')]
    assert 'name="tx.burst_ms"' in fold and "Burst for a lone sender (ms)" in fold, fold[:300]
    assert rest.patch(f"/buses/{OFF}", {"tx": {"burst_ms": 8}})[0] == 200
    print("tx.burst_ms: 8 on a bus stored without it; PATCH without it keeps it, PUT without "
          "it gives the default; 0..50 else 400; in the folded transmission settings  OK")


def _tags(page: str, attr: str) -> dict[str, str]:
    """attr's value -> the whole tag, of the inputs and selects that have attr."""
    out = {}
    for tag in re.findall(r"<(?:input|select|option)\b[^>]*>", page):
        m = re.search(attr + r'="([^"]+)"', tag)
        if m:
            out[m.group(1)] = tag
    return out


def test_modes_in_the_forms(admin: Browser, adm: Api, edit: str) -> None:
    """The driver-test modes and TDC in the bus form and the Settings tab: the simulated
    adapter has every one; an adapter that lacks one has it greyed out (unless it is on)
    with the reason; the TDC values only under the CAN FD part."""
    from ser2netweb.web.routes import can_pages
    caps = _tags(edit, "data-cap")
    assert set(caps) == {"one-shot", "cc-len8-dlc", "loopback", "presume-ack",
                         "triple-sampling", "fd-non-iso", "tdc-auto", "tdc-manual"}, set(caps)
    assert not any(" disabled" in tag for tag in caps.values()), "the simulated adapter has all"
    assert re.search(r'data-show-when="bus.fd=true">\s*<label>[^<]*<select name="bus.tdc_mode"',
                     edit), "TDC under the CAN FD part"
    assert 'data-show-when="bus.tdc_mode=manual">tdcv' in edit
    # the Settings tab: the same modes, the TDC mode as text
    st, _h, page = admin.get(f"/can/{LAB}")
    live = _tags(page, "data-s")
    for key in ("one_shot", "cc_len8_dlc", "loopback", "presume_ack", "triple_sampling",
                "fd_non_iso", "tdc_mode", "tdcv", "tdco", "tdcf"):
        assert key in live, f"the Settings tab has no {key}"
    assert 'data-st="text"' in live["tdc_mode"] and " disabled" not in live["loopback"]
    assert 'data-show-when="tdc_mode=auto,manual">tdco' in page
    assert 'name="rawdlc"' in page, "the transmit form offers a DLC of 9..15"
    # an adapter through python-can other than Kvaser: none of them (greyed out, with the
    # reason)
    pc = {"name": "pc-bus", "enabled": False, "adapter": {"backend": "pythoncan",
                                                          "pythoncan": {"interface": "pcan"}},
          "bus": {"listen_only": False, "loopback": True}}
    st, out = adm.post("/buses", pc)
    assert st == 201, out
    st, _h, form = admin.get(f"/can/{out['id']}/edit")
    caps = _tags(form, "data-cap")
    assert " disabled" in caps["cc-len8-dlc"] and " disabled" in caps["tdc-auto"], caps
    assert " disabled" not in caps["loopback"] and "checked" in caps["loopback"], \
        "a mode that is on can be switched off"
    assert form.count("this adapter’s driver does not offer it</span>") >= 6, "the reason"
    assert adm.delete(f"/buses/{out['id']}")[0] == 200
    # a Kvaser channel through CANlib: what CANlib can set (the channel's caps once it is
    # open); loopback, presume-ack, manual TDC and one-shot not
    pc["adapter"]["pythoncan"]["interface"] = "kvaser"
    pc["bus"]["loopback"] = False
    st, out = adm.post("/buses", pc)
    assert st == 201, out
    st, _h, form = admin.get(f"/can/{out['id']}/edit")
    caps = _tags(form, "data-cap")
    for mode in ("cc-len8-dlc", "triple-sampling", "fd-non-iso", "tdc-auto"):
        assert " disabled" not in caps[mode], (mode, caps[mode])
    for mode in ("loopback", "presume-ack", "tdc-manual", "one-shot"):
        assert " disabled" in caps[mode], (mode, caps[mode])
    assert adm.delete(f"/buses/{out['id']}")[0] == 200
    bus = CanBusConfig.from_dict({"name": "x", "adapter": {"backend": "pythoncan",
                                                           "pythoncan": {"interface": "kvaser"}}})
    offered = can_pages.modes_offered({"adapter": {"caps": ["fd", "cc-len8-dlc",
                                                            "triple-sampling"]}}, bus)
    assert offered["cc-len8-dlc"] and not offered["fd-non-iso"] and not offered["tdc-auto"]
    # what is known of an adapter: its driver's modes; nothing known: all offered
    bus = CanBusConfig.from_dict({"name": "x", "adapter": {"backend": "socketcan",
                                                           "channel": "can0"}})
    st = {"link": {"detail": {"ctrlmode_supported": ["fd", "listen-only", "cc-len8-dlc"]}}}
    offered = can_pages.modes_offered(st, bus)
    assert offered["cc-len8-dlc"] and not offered["loopback"] and not offered["tdc-auto"]
    assert all(can_pages.modes_offered({}, bus).values())
    # a kernel that does not say which modes (before 6.0): TDC only where the interface
    # reports TDC limits (IFLA_CAN_TDC), the rest offered
    st = {"link": {"detail": {"kind": "can", "driver": "kvaser_usb"}}}
    offered = can_pages.modes_offered(st, bus)
    assert not offered["tdc-auto"] and not offered["tdc-manual"], offered
    assert offered["loopback"] and offered["fd-non-iso"], offered
    st["link"]["detail"]["tdc_const"] = {"tdco_min": 0, "tdco_max": 127}
    assert all(can_pages.modes_offered(st, bus).values())
    print("forms: the driver-test modes and TDC in the bus form and the Settings tab (TDC "
          "under CAN FD), greyed out with the reason where the adapter lacks them (python-can "
          "but Kvaser; CANlib's for a Kvaser channel; a driver's modes), a mode that is on stays "
          "switchable; a DLC of 9..15 to send  OK")


STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "ser2netweb",
                      "web", "static")


def node_run(js_file: str, patterns: tuple[str, ...], script: str, data: object) -> object:
    """Runs functions of a page's script (the parts found by `patterns`) with node:
    `script` uses them and `data` (JSON on stdin as DATA) and writes its JSON answer. None
    without node."""
    node = shutil.which("node")
    if not node:
        return None
    src = open(os.path.join(STATIC, js_file), encoding="utf-8").read()
    parts = []
    for pattern in patterns:
        code = re.search(pattern, src, re.S)
        assert code, f"{pattern} not found in {js_file}"
        parts.append(code.group(0))
    out = subprocess.run([node, "-e", "".join(parts) + "\nvar DATA = JSON.parse(require('fs')"
                          ".readFileSync(0, 'utf8'));\n" + script], input=json.dumps(data),
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_offer_modes_js() -> None:
    """can.js's offerModes (the bus form, an adapter picked): the modes the adapter's
    driver has, and the ones it is known to lack all the same (a Linux interface without
    TDC limits: adapters()' "lacks"), greyed out and switched off."""
    script = r"""
function el(tag, cap, on) {
  var parent = {value: on && tag === "OPTION" ? cap : "", changed: 0,
                querySelector: function () { return null; },
                dispatchEvent: function () { this.changed++; }};
  return {tagName: tag, cap: cap, checked: !!on, selected: !!on, disabled: false,
          parentNode: parent, getAttribute: function () { return this.cap; }};
}
global.Event = function (type) { this.type = type; };
var out = DATA.map(function (c) {
  var items = [el("INPUT", "loopback", true), el("INPUT", "fd-non-iso", false),
               el("OPTION", "tdc-auto", true), el("OPTION", "tdc-manual", false)];
  offerModes({querySelectorAll: function () { return items; }}, c[0], c[1]);
  return items.map(function (x) {
    return [x.cap, x.disabled, x.tagName === "OPTION" ? x.parentNode.value : x.checked];
  });
});
process.stdout.write(JSON.stringify(out));
"""
    cases = [[None, ["tdc-auto", "tdc-manual"]], [None, None], [None, []],
             [["loopback", "tdc-auto", "tdc-manual"], None]]
    got = node_run("can.js", (r"\n  function offerModes\(.*?\n  \}\n",), script, cases)
    if got is None:
        print("SKIP: node is not installed: can.js's offerModes is not run")
        return
    assert got[0] == [["loopback", False, True], ["fd-non-iso", False, False],
                      ["tdc-auto", True, ""], ["tdc-manual", True, ""]], got[0]
    assert got[1] == got[2] == [["loopback", False, True], ["fd-non-iso", False, False],
                                ["tdc-auto", False, "tdc-auto"], ["tdc-manual", False, ""]], got
    assert got[3] == [["loopback", False, True], ["fd-non-iso", True, False],
                      ["tdc-auto", False, "tdc-auto"], ["tdc-manual", False, ""]], got[3]
    print("can.js offerModes: an adapter's modes and those it lacks all the same (TDC "
          "without its limits) greyed out and switched off, nothing where it does not say "
          "(node)  OK")


def test_trace_candump_js() -> None:
    """The Trace tab's Save what is shown (candump) writes each frame as the server's
    candump does (formats/candump.py frame_text, run with node on can-trace.js's
    candumpText): a raw DLC 9..15 of an 8-byte classic frame as _X, a remote request's too
    (123#R8_C)."""
    from ser2netweb.can.formats._base import id_text
    from ser2netweb.can.formats.candump import frame_text
    from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI,
                                      F_FD, F_TX, Frame)
    frames = [(0x123, 0, b"\xde\xad"), (0x18DAF110 | CAN_EFF_FLAG, F_TX, b"\x01"),
              (0x123, 0xC << 4, bytes(range(8))),            # raw DLC 12
              (0x123 | CAN_RTR_FLAG, 0, b""), (0x7DF | CAN_RTR_FLAG, 0, 4),
              (0x123 | CAN_RTR_FLAG, 0xC << 4, 8),           # remote request, raw DLC 12
              (0x1ABCDEF | CAN_EFF_FLAG | CAN_RTR_FLAG, 0xF << 4, 8),
              (0x123, F_FD | F_BRS, bytes(12)), (0x123, F_FD | F_ESI, b"\x01"),
              (CAN_ERR_FLAG | 0x004, 0, bytes([0, 4, 0, 0, 0, 0, 0, 0]))]
    cases, want = [], []
    for can_id, flags, data in frames:
        length = data if isinstance(data, int) else len(data)
        payload = b"" if isinstance(data, int) else data
        f = Frame(1, 0, 0, can_id, flags, length, payload, 0)
        want.append(frame_text(f))
        ident = "" if can_id & CAN_ERR_FLAG else id_text(can_id)
        cases.append([{"id": can_id, "fl": flags, "len": length}, ident, payload.hex().upper()])
    script = ("process.stdout.write(JSON.stringify(DATA.map(function (c) "
              "{ return candumpText(c[0], c[1], c[2]); })));")
    got = node_run("can-trace.js", (r"\n  var EFF = [^\n]*\n  var F_FD = [^\n]*\n",
                                    r"\n  function rawDlc\(f\) [^\n]*\n",
                                    r"\n  function candumpText\(.*?\n  \}\n",
                                    r"\n  function pad\(n, w\) [^\n]*\n"), script, cases)
    if got is None:
        print("SKIP: node is not installed: can-trace.js's candump lines are not compared")
        return
    assert "123#R8_C" in want and "01ABCDEF#R8_F" in want, want
    assert got == want, list(zip(got, want, strict=True))
    print(f"Trace tab, save as candump: {len(want)} kinds of frame as the server writes them "
          "(a remote request's raw DLC too; node)  OK")


def test_page_status() -> None:
    """What the header and the list say of an adapter that is away and of a lease."""
    import types

    from ser2netweb import i18n
    from ser2netweb.web.routes.can_pages import page_status
    bus = types.SimpleNamespace(id="b1")

    def shown(st):
        return page_status(types.SimpleNamespace(can=types.SimpleNamespace(
            status=lambda _bid: st)), bus)
    token = i18n.set_language("tr")
    try:
        for error, text, down in (
                ("There is no network interface can0 (the adapter is unplugged, or its driver "
                 "is not loaded).", "can0 ağ arayüzü yok (adaptör takılı değil ya da sürücüsü "
                                    "yüklü değil).", False),
                ("No CAN adapter with serial number A1:0 is plugged in.",
                 "Seri numarası A1:0 olan bir CAN adaptörü takılı değil.", False),
                ("The network interface can0 went down.", "can0 ağ arayüzü kapalı (down).", True),
                ("something else {0}", "something else {0}", False), ("", "", False)):
            st = shown({"error": error})
            assert (st["error_text"], st["down"], st["error"]) == (text, down, error), st
        lend = {"text": "lent to hk from 10.0.0.5 until 14:30",
                "lease": {"user": "hk", "client": "10.0.0.5", "until_text": "14:30"}}
        raw = {"lend": lend}
        assert shown(raw)["lend"]["text"] == \
            "hk kullanıcısına 10.0.0.5 adresinden 14:30 saatine kadar ödünç verildi"
        assert raw["lend"]["text"].startswith("lent to"), "the REST API's text stays"
    finally:
        i18n.reset(token)
    print("an adapter that is away and a lease in the page's language  OK")


def test_end_texts_js() -> None:
    """can-record.js: why a capture or timeline ended, in words of the page."""
    got = node_run("can-record.js", (r"\n  var ENDS = .*?\};\n", r"\n  function endText\(.*?\n  \}\n",
                                     r"\n  function detailText\(.*?\n  \}\n"), """
function t(key, text, a) { return key + "|" + text.replace("{0}", a); }
process.stdout.write(JSON.stringify([DATA[0].map(endText), DATA[1].map(detailText)]));
""", [["max_s reached", "stopped by adm", "stopped", "a new reason"],
      [{"detail": "started"}, {"detail": "bus state bus-off"}, {"kind": "serial"}]])
    if got is None:
        print("SKIP: node is not installed: can-record.js's end texts are not run")
        return
    assert got == [["end_max_s|the longest time is over", "end_by|stopped by adm",
                    "end_stopped|stopped", "a new reason"],
                   ["cap_start_now|at once", "cap_t_state|bus state bus-off", "serial"]], got
    # every reason the engine gives has its words
    from ser2netweb.can import record, timeline
    src = "".join(open(m.__file__, encoding="utf-8").read() for m in (record, timeline))
    js = open(os.path.join(STATIC, "can-record.js"), encoding="utf-8").read()
    for why in set(re.findall(r'_finish\("([^"]+)"|end_reason = "([^"]+)"', src)):
        assert f'"{why[0] or why[1]}": [' in js, why
    print("captures and timelines: why they ended, in the page's words (node)  OK")


def test_service_host() -> None:
    import types

    from ser2netweb.web.routes.can_pages import service_host

    def page(host):
        return types.SimpleNamespace(url=types.SimpleNamespace(hostname=host))
    for host, bind_ip, shown in (("ser2net.lan", "10.0.0.5", "10.0.0.5"),
                                 ("ser2net.lan", "fd00::5", "[fd00::5]"),
                                 ("ser2net.lan", "0.0.0.0", "ser2net.lan"),
                                 ("fd00::1", "0.0.0.0", "[fd00::1]"),
                                 ("10.0.0.9", "::", "10.0.0.9"),
                                 (None, "::", "localhost")):
        assert service_host(page(host), bind_ip) == shown, (host, bind_ip, shown)
    print("connect lines: a service's own address, else the page's host (IPv6 in brackets)  OK")


def main() -> None:
    test_service_host()
    test_offer_modes_js()
    test_trace_candump_js()
    test_end_texts_js()
    test_page_status()
    test_pages()
    print("\nPASS: the CAN pages")


if __name__ == "__main__":
    main()
