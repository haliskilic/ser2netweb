"""Web panel layout with long names: nothing may stick out of its panel (issue #26).

Long mapping names, /dev/serial/by-id/... paths, remote host names and error
messages used to make the mappings and cluster tables wider than their panel: the
row buttons (then Start/Stop/Restart/Edit/Log/Monitor/Copy/Delete) ended up outside it
and the whole page scrolled sideways. This drives a real browser (Playwright +
Chromium) against two real nodes — A shows B through a manual cluster peer — whose
mappings use such values, at desktop, half-screen, tablet and phone widths, and
checks the dashboard, the console / edit views and a mapping's History panel with each
of its tabs (the traffic history, the log, the trace files), a Modbus gateway's points
editor (fields per point, a test read's answer), the settings page (users with row buttons,
a backup's restore preview, a classic ser2net file's import preview) — in English and again
in Turkish, whose texts are longer:

  * the page never scrolls sideways and no table needs horizontal scrolling
    (wide windows: the table fits; narrow ones: its rows become cards); from 1100 px on a
    mapping row's buttons (its state action, Console, History, More) take one line;
  * every element stays inside its panel; row buttons stay inside their cell
    and never overlap; no cell's content overflows the cell;
  * the browser reports no errors (e.g. a Content-Security-Policy violation);
  * the filter rows take one line (the dashboard's toolbar) or two (the audit log's
    filters, with the long account names in its user filter) in wide windows instead of
    a line per field, and their search boxes are drawn like the other fields;
  * the self-refreshing panels (mappings, cluster, ports) aren't refreshed while the tab
    is hidden (a cluster refresh makes the node ask every peer) and are refreshed as soon
    as the tab is shown again;
  * the mappings table (live_checks): the clients' connection times count on in the
    browser; an answer with only new counters updates those cells, the rows and the focus
    stay; the table isn't replaced under a pressed pointer or a text selection; the log
    panel keeps its lines while scrolled down;
  * what app.js does around the dashboard's requests (feedback_checks): the keyboard
    focus survives the table's refreshes; a panel opened from far down the page comes
    into view and takes the focus, which goes back to its button on Cancel (the row's More
    for Edit and the other items of its menu, 3.10.0); unsaved
    form changes are not thrown away without asking; a save says so and the focus goes
    back to the row; Shift+Tab leaves the console, whose typing hint is for the text view
    only, and which says so and connects again when its mapping restarts (a code page's
    text decoded and typed by app.js); a failed action, a lost connection
    and an ended session are shown (refreshing panels marked "not up to date") and
    cleared once requests work again; a bulk action acts on the ticked rows shown only
    ("Select all shown" ticks those), asks first with the counts and clears the
    selection; a filter that matches nothing says so, with a button that clears it; a
    search finds Turkish names in any letter case ('istanbul', 'ıstanbul' find
    'İSTANBUL'), names sort with numbers as numbers (Hat 2 before Hat 10), and the
    filter comes back as it was typed;
  * the console (console_checks; xterm.js 6 and its fit addon): the columns end where its
    scrollbar begins, at every width and in both languages; the wheel, the scrollbar and
    a finger scroll the lines kept above, and a finger at the first line scrolls the
    page; the hex view's heading takes one line in a wide window; the console adds no
    script error and no Content-Security-Policy violation;
  * Settings → Single sign-on: when the request reached the server with another address
    than the browser's (a reverse proxy's X-Forwarded-Host), the redirect URI for the
    browser's address is shown too, and not otherwise;
  * (3.8.0) the mapping form's Bootloader part (bootloader_checks): a change in it counts
    as unsaved; when only it changed, only it is saved (the mapping is not sent), and a
    refusal is said with the reason at its field, the form open; the row then shows the board's type
    and a Bootloader button that opens the console with its pane (the layout at every
    width: the rows' bootloader line and button, the form's every group, a read-only
    mapping's pane with its stored data);
  * the mapping form's Device field: "Other device path…" gives the select's name to the
    text box (the typed path is posted as serial_port), ↻ lists the ports again and keeps
    the typed path; the ports panel's Refresh keeps "show all ports";
  * Settings notes a browser clock 10 minutes off the server's (Playwright's fake clock in
    a context of its own; the machine's clock is not touched), inside its panel, and
    shows no note while the clocks agree;
  * the mapping form of every kitchen-sink mapping (tests/_form_cases.py), on this node
    and on the peer, posts what tests/_formsubmit.py says a browser posts, and saving
    it unchanged keeps every setting of the mapping;
  * a mapping's History panel (feedback_checks): its tabs by the keyboard (arrow keys, Home,
    End), the log loaded only when its tab is first shown and not refreshed while it is
    hidden;
  * History's Trace files tab starts and stops a timed recording, and TLS files uploaded from the
    mapping form are checked, their paths put into the form's fields (now unsaved);
  * the CAN pages (the buses, a bus's page with each of its tabs and "connect from your PC",
    its form, a new bus's form) at every width / at a tablet's and a phone's, in both
    languages, with long names, an adapter that is not plugged in and one that may be lent;
  * the CAN bus page against two buses on one simulated bus (can_checks): the trace shows
    the frames as they come, newest at the bottom, and follows them unless scrolled up; a
    burst of 4000 frames keeps the page's rows bounded (only those in view are drawn) and
    the page responsive; the History tab's own tabs (Sessions / Events) keep the bus's
    History tab shown, and showing the Log tab again asks for the log once; pause, the identifier filter, the time columns, saving what is
    shown and downloading the ring; a frame sent from the Transmit tab says "sent" and
    shows in the trace as sent by this adapter, a frame too long for a classic bus is not
    sent; a byte that changed is marked in the identifiers; a lock shows in the header; the
    form saved unchanged keeps every setting of the bus, and a new bus can't be saved
    before listen only / take part is chosen; a stopped bus's trace waits without a
    refused connection.

Opt-in: needs `pip install playwright && python -m playwright install chromium`.
Skipped when Playwright or its browser is missing, unless SER2NETWEB_UI_TESTS=1 (the
CI 'ui' job sets it, so a missing browser fails there instead of skipping). Set
SER2NETWEB_UI_ARTIFACTS=<dir> to keep a screenshot of every page and width.
Like test_cluster.py, the two nodes open their UDP cluster-discovery socket.

Run: python3 tests/web/test_ui_layout.py
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, ROOT)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _form_cases as form_cases
from tests._formsubmit import browser_post
from tests._server import free_port

from ser2netweb import envvars
from ser2netweb.web.auth import hash_password

REQUIRED = envvars.get("SER2NETWEB_UI_TESTS") == "1"
ARTIFACTS = envvars.get("SER2NETWEB_UI_ARTIFACTS", "")
WIDTHS = (1440, 1280, 1100, 1024, 960, 768, 390)  # desktop … half-screen … tablet … phone

with open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8") as _fh:
    TR = json.load(_fh)

LONG_NAME = "PRODUCTION_LINE_3_PLC_SIEMENS_S7_1500_MAIN_CONTROLLER_BUILDING_B_EAST_WING"
LONG_WORDS = "Packaging line 2 weighing scale near the north loading dock (Mettler Toledo IND780)"
BY_ID = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0"
LONG_HOST = "very-long-hostname-for-the-remote-serial-server.factory-floor.example-industries.internal"
USER = "operations.supervisor.building-b.east-wing"   # long account name in the top bar
TRACE_ID = "uilayout0001"  # the long-named mapping traces: History's Trace files tab's file rows
SHORT_ID = "uilayoutshrt"  # "short" (its bootloader: demo_bootenv)
TRACE_NAME = "production-line-3-plc-siemens-s7-1500-main-controller-building-b-east.trace"
PASSWORD = "layout-pass-123"

# Returns a list of human-readable layout problems on the current page.
CHECK_JS = r"""() => {
  const bad = [], vw = window.innerWidth;
  const label = el => el.tagName.toLowerCase() + ' "' +
      (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 40) + '"';
  const inside = (r, box) => r.left >= box.left - 1 && r.right <= box.right + 1;
  const shown = el => { const r = el.getBoundingClientRect(); return r.width > 0 || r.height > 0; };
  const span = r => `[${Math.round(r.left)}..${Math.round(r.right)}]`;

  const sw = document.documentElement.scrollWidth;
  if (sw > vw + 1) bad.push(`page scrolls sideways: ${sw}px wide in a ${vw}px window`);
  for (const sc of document.querySelectorAll('.table-scroll'))
    if (sc.scrollWidth > sc.clientWidth + 1)
      bad.push(`table needs sideways scrolling: ${sc.scrollWidth}px in ${sc.clientWidth}px`);

  for (const panel of document.querySelectorAll('.panel')) {
    const pr = panel.getBoundingClientRect();
    for (const el of panel.querySelectorAll(
        'button, a.btn, td, th, .state, .tag, .peer, h2, h3, input, select, .err-small')) {
      if (!shown(el)) continue;
      const r = el.getBoundingClientRect();
      if (!inside(r, pr)) bad.push(`${label(el)} sticks out of its panel: ${span(r)} vs ${span(pr)}`);
    }
    for (const td of panel.querySelectorAll('td')) {
      if (shown(td) && td.scrollWidth > td.clientWidth + 1)
        bad.push(`${label(td)} overflows its cell (${td.scrollWidth} > ${td.clientWidth}px)`);
    }
    for (const group of panel.querySelectorAll('.row-actions, .actions')) {
      const box = (group.closest('td') || group.parentElement).getBoundingClientRect();
      const btns = [...group.querySelectorAll('button, a.btn')].filter(shown)
                     .map(b => [b, b.getBoundingClientRect()]);
      for (const [b, r] of btns)
        if (!inside(r, box)) bad.push(`button ${label(b)} outside its cell: ${span(r)} vs ${span(box)}`);
      for (let i = 0; i < btns.length; i++)
        for (let j = i + 1; j < btns.length; j++) {
          const a = btns[i][1], c = btns[j][1];
          if (a.left < c.right - 1 && c.left < a.right - 1 && a.top < c.bottom - 1 && c.top < a.bottom - 1)
            bad.push(`buttons overlap: ${label(btns[i][0])} / ${label(btns[j][0])}`);
        }
    }
  }
  for (const el of document.querySelectorAll('.topbar *')) {
    const r = el.getBoundingClientRect();
    if (shown(el) && r.right > vw + 1) bad.push(`top bar ${label(el)} goes past the window edge`);
  }
  return bad;
}"""


# (3.10.0) The mappings whose row buttons (state action, Console, History, More) are not on
# one line; (3.11.0) the CAN buses' (state action, Open, More) and the LAN cluster's peers'
# (state action, History, More) too, and the rows of what was deleted live (Save as default,
# Back to default: a .btn-group in .row-actions) in all three.
ROW_LINES_JS = r"""() => [...document.querySelectorAll(
    '#mappings tr[data-mid], #mappings tr[data-removed-mid], #can-buses tr[data-bid],'
    + ' #can-buses tr[data-removed-bid], #cluster tr')].filter(tr => {
  const tops = [...tr.querySelectorAll('.row-actions > .btn, .row-actions > .menu > .btn,'
                                       + ' .row-actions > .btn-group > .btn')]
    .filter(b => b.getBoundingClientRect().width > 0).map(b => Math.round(b.getBoundingClientRect().top));
  return tops.length && Math.max(...tops) - Math.min(...tops) > 2;
}).map(tr => tr.dataset.name || (tr.querySelector('[id$="-name"]') || {}).textContent)"""


# The filter rows (the dashboard's toolbar, the audit log's filters): how many lines their
# visible fields take, and whether a search box is drawn by the browser (white) rather than
# like the other fields.
FILTER_ROW_JS = r"""sel => {
  const row = document.querySelector(sel);
  if (!row) return null;
  // a line starts with a field below the previous line (the fields of one line differ in
  // height, and the row centres them)
  const boxes = [...row.children].map(el => el.getBoundingClientRect())
                .filter(r => r.width > 0).sort((a, b) => a.top - b.top);
  let lines = 0, bottom = -Infinity;
  for (const r of boxes) {
    if (r.top >= bottom - 1) { lines++; bottom = r.bottom; }
    else bottom = Math.max(bottom, r.bottom);
  }
  const search = row.querySelector('input[type=search]');
  return {lines, searchBg: getComputedStyle(search).backgroundColor,
          pageBg: getComputedStyle(document.body).backgroundColor};
}"""


# (3.10.0) the mapping form's advanced settings are folded sections, and (3.11.0) a CAN
# bus's form's: here they open as soon as a form is shown, so that the layout of every field
# is checked and the steps below reach the fields in them (tests/web/test_ui_controls.py
# checks the folded forms)
OPEN_SECTIONS = """document.addEventListener("htmx:afterSettle", function () {
  document.querySelectorAll("#form-panel details.fsec:not([open])").forEach(function (d) { d.open = true; });
});
document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll("form[data-sections] details.fsec:not([open])").forEach(function (d) { d.open = true; });
});"""


def new_page(owner, **kwargs):
    """owner.new_page(...) (a browser or a context) whose mapping and CAN bus forms open
    their sections."""
    page = owner.new_page(**kwargs)
    page.add_init_script(OPEN_SECTIONS)
    return page


def row_click(row, name):
    """A mapping row's button by its name: Restart, Bootloader, Edit, Copy and Delete are
    items of the row's More menu (3.10.0), which is opened first."""
    b = row.get_by_role("button", name=name, exact=True)
    if b.count() and b.first.is_visible():
        b.first.click()
        return
    row.locator("[data-menu-toggle]").first.click()
    row.get_by_role("menuitem", name=name, exact=True).first.click()


def wait_port(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def demo_mappings(prefix, raw_port):
    """Worst-case values: an unbroken 75-char name, a by-id path, a long remote host,
    a serial↔serial bridge; enabled ones fail to open their port → long errors."""
    return [
        {"id": TRACE_ID, "name": prefix + LONG_NAME, "enabled": True,
         "serial": {"port": BY_ID, "baudrate": 115200, "flowcontrol": "rtscts"},
         "network": {"mode": "server", "protocol": "rfc2217", "bind_ip": "127.0.0.1",
                     "port": free_port(), "read_only": True},
         "options": {"trace_both": TRACE_NAME, "trace_keep": 50}},
        {"name": prefix + LONG_WORDS, "enabled": False,
         "serial": {"port": BY_ID + "-second", "baudrate": 9600},
         "network": {"mode": "client", "protocol": "raw", "remote_host": LONG_HOST, "remote_port": 4001}},
        {"name": prefix + "bridge_" + LONG_NAME.lower(), "enabled": False, "kind": "serialbridge",
         "serial": {"port": BY_ID, "baudrate": 115200},
         "serial_b": {"port": BY_ID.replace("A50285BI", "B71234CD"), "baudrate": 115200}},
        {"id": SHORT_ID, "name": prefix + "short", "enabled": True, "serial": {"port": "/dev/ttyUSB0"},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": raw_port, "max_connections": 4}},
        # Turkish names for the search and the sort (feedback_checks)
        {"name": prefix + "İSTANBUL Hat 10", "enabled": False, "serial": {"port": "/dev/ttyUSB1"},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": free_port()}},
        {"name": prefix + "istanbul hat 2", "enabled": False, "serial": {"port": "/dev/ttyUSB2"},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": free_port()}},
    ]


def demo_bootenv():
    """(3.8.0) The bootloaders of node A: the long-named mapping (read-only: its console's
    pane shows the stored data only) is a U-Boot board with a default environment and a
    two-step webhook reset with its secrets (its form shows nearly every field, and long
    values); "short" another bootloader without a default environment."""
    return {"profiles": {"lab": {"vars": {"ipaddr": "{ip}"}, "params": [
                {"name": "ip", "kind": "ipv4",
                 "label": "IP address of the board on the bench network " + LONG_WORDS}]}},
            "mappings": {TRACE_ID: {"profile": "lab", "values": {"ip": "10.0.0.5"},
                                    "mode": "merge", "expect": {"serial#": "SN-" + LONG_NAME}}},
            "boards": {TRACE_ID: {"type": "uboot", "options": {
                           "prompt": "=> ", "autoboot": {"key": "text"},
                           "reset": {"method": "webhook", "webhook_mode": "two_step",
                                     "off_body": '{"outlet": "3", "state": "off"}'}},
                           "credentials": {"stop_string": "st0p",
                                           "webhook_off_url": f"https://{LONG_HOST}/outlet/3/off",
                                           "webhook_on_url": f"https://{LONG_HOST}/outlet/3/on",
                                           "webhook_header": "Authorization: Bearer x"}},
                       SHORT_ID: {"type": "custom"}}}


CAN_LONG = "PRODUCTION_LINE_3_CAN_ENGINE_CONTROL_UNIT_TEST_BENCH_EAST_WING"  # (64 at most)
CAN_IDS = ("uilayoutcan1", "uilayoutcan2", "uilayoutcan3", "uilayoutcan4")


def demo_can_buses():
    """CAN buses: two on one simulated bus, which take part (the second sends a periodic
    list, so frames flow), with a long name and a network service; an adapter that is not
    plugged in (its long error; it may be lent over USB/IP); one switched off."""
    sim = {"backend": "sim", "channel": "ui-layout-can"}
    bus = {"bitrate": 125000, "listen_only": False}
    tx = {"enabled": True, "session_queue": 5000, "max_age_ms": 5000}
    return [
        {"id": CAN_IDS[0], "name": CAN_LONG, "adapter": sim, "bus": bus,
         "tx": dict(tx, operators_may_configure=True),
         "services": {"socketcand": {"enabled": True, "port": free_port()}},
         "signals": {"e2e": [{"message": "Fast", "counter": "Counter", "checksum": "Crc",
                              "method": "crc8_autosar", "data_id": 42}]},
         "alerts": {"enabled": False, "rules": [
             {"id": "uialert00001", "name": "Engine speed out of range on the test bench",
              "kind": "signal", "message": "Fast", "signal": "Speed", "op": "outside",
              "low": 0.0, "high": 120.0, "hysteresis": 2.0},
             {"id": "uialert00002", "name": "", "kind": "silent", "seconds": 5.0}]},
         "mqtt": {"host": LONG_HOST, "base_topic": "factory/line3/can/" + CAN_LONG.lower(),
                  "password": "never-in-the-page"},
         "notes": "Bench 2 · the ECU under test; " + LONG_WORDS},
        {"id": CAN_IDS[1], "name": "Motor ECU — Hat 2 (gönderen)", "adapter": sim, "bus": bus,
         "tx": dict(tx, periodic=[
             {"can_id": "123", "data": "0102030405060708", "period_ms": 100, "note": LONG_WORDS},
             {"can_id": "18DAF110x", "data": "0211", "period_ms": 500}])},
        {"id": CAN_IDS[2], "name": "kvaser-" + LONG_NAME.lower(),
         "adapter": {"backend": "socketcan", "channel": "can9", "match": {"serial": "12345678"}},
         "lend": {"enabled": True, "bind_ip": "127.0.0.1", "port": free_port()}},
        {"id": CAN_IDS[3], "name": "off", "enabled": False,
         "adapter": {"backend": "sim", "channel": "ui-layout-can-off"}, "bus": bus, "tx": tx},
    ]


CAN_DB = "Powertrain_CAN_Engine_Control_Module_Matrix_v12.3.dbc"   # a long database name


def can_tools_setup(page, base, problems):
    """The CAN bus page's tabs of signals, simulation and tools get something to show: a
    database on the two buses on one simulated bus, the second plays node SIM of it (the
    rest-bus simulation, as the signed-in admin), a finished counter check and a running
    responder on the first."""
    from tests._can_db import DBC
    page.goto(f"{base}/can")
    token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")

    def call(method, path, body=None, raw=None):
        headers = {"X-CSRF-Token": token, "Content-Type": "application/octet-stream"
                   if raw is not None else "application/json"}
        r = page.request.fetch(base + "/api/can" + path, method=method, headers=headers,
                               data=raw if raw is not None else json.dumps(body or {}))
        if r.status >= 300:
            problems.append(f"CAN tools set-up: {method} {path} -> {r.status} {r.text()[:200]}")
        return r

    for bid in CAN_IDS[:2]:
        call("PUT", f"/buses/{bid}/databases/{CAN_DB}", raw=DBC.encode())
    call("POST", f"/buses/{CAN_IDS[1]}/restbus/start", {"nodes": ["SIM"]})
    call("POST", f"/buses/{CAN_IDS[0]}/jobs", {"kind": "sequence", "params": {
        "id": "100", "duration_s": 1}})
    call("POST", f"/buses/{CAN_IDS[0]}/jobs", {"kind": "responder", "params": {
        "rules": [{"id": "7FF", "reply_id": "7FE", "reply_mode": "fixed", "reply_data": "00"}]}})
    # the Recording and Replay tabs and the timeline's page: a finished capture (its file),
    # an armed one, the continuous trace writing, a replay waiting in step mode, a timeline
    # of both buses and a mapping with a trigger
    first = call("POST", f"/buses/{CAN_IDS[0]}/captures", {
        "label": "engine-start-" + LONG_NAME.lower()[:20], "pre_s": 2, "post_s": 0.5}).json()
    call("POST", f"/buses/{CAN_IDS[0]}/captures", {
        "label": "hardfault", "pre_s": 10, "post_s": 5,
        "start": {"kind": "frame", "can_id": "7DF", "data": "0201"},
        "stop": {"kind": "error", "classes": ["bus-off"]}})
    call("PATCH", f"/buses/{CAN_IDS[0]}", {"record": {"trace": True}})
    page.wait_for_timeout(1500)
    r = call("GET", f"/buses/{CAN_IDS[0]}/captures/{first.get('id')}").json()
    for name in (r.get("result") or {}).get("files") or []:
        call("POST", f"/buses/{CAN_IDS[0]}/replays", {"file": name, "step": True, "loops": 0,
                                                      "remap": {"123": "124"}})
        break
    else:
        problems.append(f"CAN recording set-up: the capture wrote no file: {r}")
    call("POST", "/timelines", {"label": "bench-" + LONG_NAME.lower()[:24],
                                "buses": [CAN_IDS[0], CAN_IDS[1]], "mappings": [TRACE_ID],
                                "rules": [{"kind": "can", "bus": CAN_IDS[0], "label": "7DF",
                                           "trigger": {"kind": "frame", "can_id": "7DF"}}]})
    page.wait_for_timeout(1000)


def kitchen_sinks():
    """Mappings with every setting other than its default (stopped: they bind nothing)."""
    return [dict(m, enabled=False) for m in form_cases.mappings()]


MODBUS_NAME = "Enerji analizörü — Hat 3 (Modbus RTU)"


def modbus_mapping(port):
    """A Modbus gateway with points of every kind the points editor shows fields for."""
    return {"name": MODBUS_NAME, "enabled": False,
            "serial": {"port": "/dev/ttyUSB7", "baudrate": 9600},
            "network": {"mode": "server", "protocol": "modbus", "bind_ip": "127.0.0.1",
                        "port": port},
            "mqtt": {"enabled": True, "host": LONG_HOST, "base_topic": "fabrika/hat3/enerji",
                     "protocol": "5", "message_expiry_s": 600},
            "modbus_poll": {"block_reads": True, "block_gap": 4, "points": [
                {"name": "Gerilim_L1_" + LONG_NAME, "unit": 1, "fn": 3, "address": 0,
                 "dtype": "float32", "word_order": "CDAB", "scale": 0.1},
                {"name": "Etiket", "unit": 1, "fn": 3, "address": 20, "dtype": "string",
                 "length": 8},
                {"name": "Alarm", "unit": 1, "fn": 3, "address": 30, "dtype": "bool", "bit": 3},
                {"name": "Ayar", "unit": 2, "fn": 3, "address": 10, "dtype": "int64",
                 "writable": True, "min": 0, "max": 100, "allowed": [0, 50, 100]}]}}


def start_node(cfg, backup=False):
    tmp = tempfile.mkdtemp(prefix="ser2net_ui_")
    path = os.path.join(tmp, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    os.makedirs(os.path.join(tmp, "traces"))  # rotated files of the trace (Trace panel)
    for n in (1, 2, 49):
        with open(os.path.join(tmp, "traces", f"{TRACE_ID}-{TRACE_NAME}.{n}"), "wb") as fh:
            fh.write(b"x" * 1500 * n)
    if backup:  # an older version in backups/, for the restore preview
        os.makedirs(os.path.join(tmp, "backups"))
        with open(os.path.join(tmp, "backups", "config-20260101T000000Z.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(dict(cfg, admin_ui=dict(cfg["admin_ui"], require_login=False),
                           users=cfg["users"][:1]), fh)
    # output to a file, never an unread pipe (a full pipe blocks the server)
    log = open(os.path.join(tmp, "server.log"), "wb")
    # (PYTHONFAULTHANDLER: a node's Python stacks on SIGABRT, for a failure's message)
    proc = subprocess.Popen([sys.executable, "ser2netweb.py", "--no-bootstrap", "--config", path],
                            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            env=dict(os.environ, PYTHONFAULTHANDLER="1"))
    return proc, tmp, log


def stacks_of(proc, tmp):
    """Linux: a node's Python stacks (faulthandler on SIGABRT: the node ends), the innermost
    frames of each thread, compact; "" elsewhere."""
    if not os.path.isdir(f"/proc/{proc.pid}"):
        return ""
    import signal
    log = os.path.join(tmp, "server.log")
    start = os.path.getsize(log)
    proc.send_signal(signal.SIGABRT)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass
    with open(log, "rb") as fh:
        fh.seek(start)
        dump = fh.read().decode("utf-8", "replace")
    import re
    out, frames = [], []
    for line in dump.splitlines():
        line = line.strip()
        if line.startswith(("Thread 0x", "Current thread 0x")):
            if frames:
                out.append(" < ".join(frames[:4]))
            frames = []
        elif m := re.match(r'File "([^"]+)", line (\d+) in (\S+)', line):
            frames.append(f"{os.path.basename(m.group(1))}:{m.group(2)} {m.group(3)}")
    if frames:
        out.append(" < ".join(frames[:4]))
    return " | ".join(out)


def live_checks(page, bad, active, row_button, press):
    """How the mappings table and the log refresh (app.js 1d): only the counters when only
    they changed; not under a pressed pointer or a text selection; the log (History's Log
    tab) not while it is scrolled down."""
    table = "document.querySelector('#mappings table')"
    mark = f"window.__table = {table}"
    same = f"{table} === window.__table"
    forget = "document.getElementById('mappings').removeAttribute('data-hash')"
    # (the table refreshes every 2 s, the log every 5 s, and a busy machine answers them
    # late: what a check needs is waited for, with a bound, not a fixed time)

    def waited(js, ms=20000):
        try:
            page.wait_for_function(js, timeout=ms)
            return True
        except Exception:
            return False

    # only the counters changed: htmx swaps their spans in, the rows (and the focus) stay.
    # (The table marked once a real answer still on its way is in: it would replace it.)
    log_id = row_button("short", "history")
    span = page.evaluate("document.querySelector('#mappings [id$=\"-bytes\"]').id")
    page.route("**/api/status*", lambda r: r.fulfill(
        status=200, headers={"Content-Type": "text/html; charset=utf-8", "HX-Reswap": "none",
                             "X-Content-Hash": "patched.counters"},
        body=f'<span id="{span}" hx-swap-oob="true">9.9 MB / 1 B</span>'))
    waited("() => !document.getElementById('mappings').classList.contains('htmx-request')")
    page.focus(f"#{log_id}")
    page.evaluate(mark)
    if not waited(f"() => document.getElementById('{span}').textContent === '9.9 MB / 1 B'"):
        bad("a counters-only answer did not update the In / Out cell")
    if not page.evaluate(same) or active() != log_id:
        bad(f"a counters-only answer replaced the table or took the focus: {active()!r}")
    page.unroute("**/api/status*")

    # a pressed pointer or a text selection in the table: it is not replaced under them.
    # Marked, pressed and its hash forgotten in one go (a refresh between two calls would be
    # shown, rightly); then an answer of a whole table while pressed (one asked without a
    # hash) is waited for, and the swap once let go
    page.evaluate("document.addEventListener('htmx:afterRequest', e => { const d = e.detail,"
                  " c = d.requestConfig || {}; if (d.xhr && d.xhr.status === 200"
                  " && /\\/api\\/status\\b/.test(c.path || '')"
                  " && !(c.headers || {})['X-Content-Hash']) window.__tables++; })")
    for what, start, end in (
            ("a pointer pressed", "document.querySelector('#mappings td').dispatchEvent("
             "new PointerEvent('pointerdown', {bubbles: true}))",
             "document.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}))"),
            ("a text selection", "(() => { const r = document.createRange(); "
             "r.selectNodeContents(document.querySelector('#mappings td.col-name span'));"
             " getSelection().removeAllRanges(); getSelection().addRange(r); })()",
             "getSelection().removeAllRanges()")):
        page.evaluate(f"(() => {{ {mark}; {start}; {forget}; window.__tables = 0; }})()")
        if not waited("() => window.__tables > 0"):
            bad(f"the table's refresh got no answer in 20 s under {what}")
        elif not page.evaluate(same):
            bad(f"the table was replaced under {what}")
        page.evaluate(end)
        if not waited(f"() => !({same})"):
            bad(f"the table was not refreshed after {what} ended")

    # the log (History's Log tab) keeps its lines while scrolled down to older ones, and
    # shows the new ones again from its next refresh once back at the newest. That comes
    # every 5 s, and a busy machine answers it late: waited for (a refresh's answer while
    # scrolled down, the swap after), not a fixed time
    press(row_button("short", "history"))
    page.wait_for_selector("#form-panel #mh-tab-log")
    page.click("#mh-tab-log")
    page.wait_for_selector("#form-panel #mh-log .logbox")
    box = "document.querySelector('#form-panel #mh-log .logbox')"
    page.evaluate(f"(() => {{ const b = {box}; b.style.maxHeight = '30px'; b.scrollTop = 20;"
                  f" window.__log = b; window.__logAnswers = 0;"
                  f" document.addEventListener('htmx:afterRequest', e => {{"
                  f" const d = e.detail, p = (d.pathInfo || {{}}).requestPath"
                  f" || (d.requestConfig || {{}}).path || '';"
                  f" if (/\\/log\\b/.test(p) && d.xhr && d.xhr.status === 200) window.__logAnswers++; }});"
                  f" document.querySelector('#mh-log [data-hash]')"
                  f".setAttribute('data-hash', 'old'); }})()")
    if not waited("() => window.__logAnswers > 0"):
        bad("the log panel's refresh got no answer in 20 s")
    elif page.evaluate(f"{box} !== window.__log"):
        bad("the log panel was refreshed while scrolled down")
    page.evaluate(f"{box}.scrollTop = 0")
    if not waited(f"() => (b => !!b && b !== window.__log)({box})"):
        bad("the log panel was not refreshed once scrolled back to the newest lines")
    page.click("#history-close")


def history_tab_checks(page, bad, active, row_button, press):
    """A mapping's History panel (_history_panel.html, history.js): its tabs by the keyboard
    (WAI-ARIA tabs: the arrow keys round the ends, Home, End; only the chosen tab takes the
    Tab key's focus); the log is asked for only when its tab is first shown; a first load
    that fails says so in the tab, and choosing the tab again loads it; the log is not
    refreshed while another tab is shown and is refreshed at once when shown again; "Open on
    a page of its own" goes with the traffic history."""
    asked = []
    log_call = re.compile(r"/log\?in=history")

    def on_request(r):
        if "/log?in=history" in r.url:
            asked.append(r.url)
    page.on("request", on_request)
    press(row_button("short", "history"))
    page.wait_for_selector("#form-panel [data-mh-tabs]")
    page.wait_for_timeout(600)
    if asked:
        bad(f"History: the log was asked for before its tab was shown: {asked}")
    # a first load that fails (the server answers 503 here): the tab says so instead of
    # "Loading…", and choosing it again tries once more
    page.route(log_call, lambda r: r.fulfill(status=503, body="busy"))
    page.click("#mh-tab-log")
    try:
        page.wait_for_selector("#form-panel #mh-log [data-mh-failed]", timeout=8000)
    except Exception:
        bad("History: a failed first load left the Log tab as it was: "
            f"{page.inner_text('#mh-log')!r}")
    page.unroute(log_call)
    page.click("#mh-tab-traffic")
    page.click("#mh-tab-log")
    try:
        page.wait_for_selector("#form-panel #mh-log .tab-tools", timeout=8000)
    except Exception:
        bad("History: choosing the Log tab again after a failed load did not load it: "
            f"{page.inner_text('#mh-log')!r}")
    page.evaluate("document.querySelectorAll('#ui-alert .dismiss').forEach(b => b.click())")
    page.click("#mh-tab-traffic")
    chosen = ("() => [...document.querySelectorAll('[data-mh-tabs] [role=tab]')]"
              ".filter(t => t.getAttribute('aria-selected') === 'true')"
              ".map(t => t.dataset.mhTab + (t.tabIndex === 0 ? '' : ' (not tabbable)'))")
    shown = ("() => [...document.querySelectorAll('[data-mh-panel]')].filter(p => !p.hidden)"
             ".map(p => p.dataset.mhPanel)")
    page.focus("#mh-tab-traffic")
    for key, want in (("ArrowRight", "log"), ("ArrowRight", "traces"), ("ArrowRight", "traffic"),
                      ("ArrowLeft", "traces"), ("Home", "traffic"), ("End", "traces"),
                      ("ArrowLeft", "log")):
        page.keyboard.press(key)
        got = [page.evaluate(chosen), page.evaluate(shown), active()]
        if got != [[want], [want], f"mh-tab-{want}"]:
            bad(f"History tabs: {key} gave {got}, not {want}")
    try:   # (the Trace files tab is hidden now: loaded, not shown)
        page.wait_for_selector("#form-panel #mh-log .tab-tools", timeout=8000)
        page.wait_for_selector("#form-panel #mh-traces #traces-refresh", state="attached",
                               timeout=8000)
    except Exception:
        bad("History: the Log or the Trace files tab did not load when shown")
    if page.is_visible("#history-page-link"):
        bad("History: 'Open on a page of its own' is shown with the Log tab")
    page.click("#mh-tab-traffic")
    if not page.is_visible("#history-page-link"):
        bad("History: 'Open on a page of its own' is not shown with the traffic history")
    n = len(asked)
    page.wait_for_timeout(6000)
    if len(asked) != n:
        bad(f"History: the hidden Log tab was refreshed: {asked[n:]}")
    page.click("#mh-tab-log")
    page.wait_for_timeout(600)
    if len(asked) <= n:   # (its 5-second refresh may come in this time too)
        bad("History: showing the Log tab again did not refresh it at once")
    page.click("#history-close")
    page.remove_listener("request", on_request)


def bootloader_checks(page, bad, row_button, press, until):
    """(3.8.0) The mapping form's Bootloader part in a browser: a change in it counts as
    unsaved; when only it changed, only it is saved (the mapping is not sent, so it is not
    applied again); a refusal is said, with the reason at its field, the form open; once
    saved, the row shows the type and a Bootloader button that opens the console with its
    pane (jobs there: "short" types)."""
    part = "#form-panel #bootloader-form"
    sent = []

    def on_request(r):
        if r.method == "POST" and r.url.endswith("/api/mappings/save"):
            sent.append(r.url)
    page.on("request", on_request)

    def field(path):
        return f'{part} [data-be-path="{path}"]'
    dirty = "() => document.querySelector('#form-panel form.mform').getAttribute('data-dirty')"
    press(row_button("short", "edit"))
    page.wait_for_selector(field("board.options.reset.method"))
    page.select_option(field("board.type"), "uboot")
    if page.evaluate(dirty) != "1":
        bad("bootloader: a change in the form's Bootloader part does not count as unsaved")
    if not page.is_visible(field("board.options.prompt")) or page.is_visible(field("board.custom.set")):
        bad("bootloader: U-Boot shows no connection fields, or another bootloader's commands")
    page.select_option(field("board.options.reset.method"), "webhook")
    page.click("#form-panel button[type=submit]")
    if not until("() => document.getElementById('ui-alert').textContent"
                 ".includes('“short” were not saved')"):
        bad("bootloader: a refused board was not said")
    if not until(f"() => document.querySelector('{part} "
                 "[data-be-err=\"board.credentials.webhook_url\"]')"):
        bad("bootloader: the reason is not at the webhook URL, or the form closed")
    elif page.input_value(field("board.options.reset.method")) != "webhook" \
            or page.evaluate(dirty) != "1":
        bad("bootloader: the form shown again lost what was typed or is not unsaved")
    page.fill(field("board.credentials.webhook_url"), "https://pdu.example/outlet/1")
    page.click("#form-panel button[type=submit]")
    if not until("() => document.getElementById('ui-status').textContent"
                 ".includes('Bootloader settings of “short” saved.')"):
        bad("bootloader: a saved board was not confirmed")
    if not until("() => { const r = document.getElementById('m-uilayoutshrt-boot');"
                 " return r && r.textContent.includes('U-Boot'); }"):
        bad("bootloader: the row does not show the board's new type")
    if sent:
        bad(f"bootloader: saving only the Bootloader part sent the mapping too: {sent}")
    page.remove_listener("request", on_request)
    press(row_button("short", "bootloader"))
    if not until("() => { const p = document.getElementById('bootenv-pane');"
                 " return p && !p.hidden && p.textContent.includes('Read from the board'); }"):
        bad("bootloader: the row's Bootloader button did not open the console's pane")
    page.click("#console-close")
    page.evaluate("document.querySelectorAll('#ui-alert .dismiss').forEach(b => b.click())")


def feedback_checks(browser, base, problems):
    """The dashboard's behaviour around its requests (app.js), in a browser context of its
    own. Failed requests are part of it: the browser's "failed to load" lines and htmx's
    error lines are expected here; a script error or a CSP violation is not."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 600})
    page = new_page(ctx)
    errors, dialogs, answer = [], [], {"accept": False}
    # (htmx logs the event name of a request that got no answer)
    expected = ("Failed to load resource", "Response Status Error Code", "net::ERR_FAILED",
                "htmx:afterRequest", "htmx:sendError")
    page.on("console", lambda m: m.type == "error" and not m.text.startswith(expected)
            and errors.append(m.text))
    page.on("pageerror", lambda e: errors.append(str(e)))

    messages = []

    def on_dialog(d):
        dialogs.append(d.type)
        messages.append(d.message)
        d.accept() if answer["accept"] else d.dismiss()
    page.on("dialog", on_dialog)

    def bad(what):
        problems.append(f"feedback: {what}")

    def active():
        return page.evaluate("document.activeElement && (document.activeElement.id || "
                             "document.activeElement.className)")

    def row_button(name, suffix):
        row = page.locator("#mappings tr", has_text=name).first
        return row.locator(f"button[id$='-{suffix}']").first.get_attribute("id")

    def press(button_id):
        """Click a row button. Not with the mouse: the table is replaced every 2 s while
        clients are connected, and a slow machine may not hit a button in time. Nor before
        htmx has taken in the table it is in: it wires the buttons of swapped-in content
        when that settles (at once since #292, 20 ms on before), and a click before then
        does nothing (checked and clicked in one go, so a refresh can't come in between)."""
        page.wait_for_function(
            "id => { const b = document.getElementById(id);"
            " if (!b || b.closest('.htmx-added, .htmx-settling')) return false;"
            " b.click(); return true; }", arg=button_id)

    def sign_in(p):
        p.goto(f"{base}/login")
        p.fill("input[name=username]", USER)
        p.fill("input[name=password]", PASSWORD)
        p.click("button[type=submit]")
        p.wait_for_url(f"{base}/")

    def until(js, ms=8000):
        try:
            page.wait_for_function(js, timeout=ms)
            return True
        except Exception:
            return False

    sign_in(page)
    page.wait_for_selector("#mappings table")
    page.evaluate("window.__swaps = 0; document.addEventListener('htmx:afterSwap', "
                  "e => { if (e.target.id === 'mappings') window.__swaps++; })")

    # the clients' connection times count on in the browser, with no answer from the server
    dur = "document.querySelector('#mappings .peer .dur').textContent"
    page.route("**/api/status*", lambda r: r.fulfill(status=204))
    first = page.evaluate(dur)
    page.wait_for_timeout(2600)
    if page.evaluate(dur) == first:
        bad(f"a client's connection time did not count on in the browser: {first!r}")
    page.unroute("**/api/status*")

    # the focus survives a refresh of the table (one that changed: its hash forgotten). The
    # next refresh asks within 2 s and a busy machine answers late: the swap is waited for
    log_id = row_button("short", "history")
    page.focus(f"#{log_id}")
    page.evaluate("window.__swaps = 0; document.getElementById('mappings').removeAttribute('data-hash')")
    if not until("() => window.__swaps >= 1", 20000):
        bad("the table was not refreshed after its hash was forgotten")
    elif not until(f"() => document.activeElement && document.activeElement.id === '{log_id}'",
                   2000):
        bad(f"a table refresh took the focus from the row's History button: {active()!r}")

    live_checks(page, bad, active, row_button, press)

    # a panel opened from far down comes into view and takes the focus; Cancel gives it back
    edit_id = row_button(LONG_NAME, "edit")
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    press(edit_id)
    page.wait_for_selector("#form-panel form")
    page.wait_for_timeout(400)
    top = page.evaluate("document.getElementById('form-panel').getBoundingClientRect().top")
    if not 0 <= top < 600:
        bad(f"the opened form panel is not in view (top {top})")
    if active() != "panel-title":
        bad(f"the opened panel did not take the focus: {active()!r}")
    # unsaved changes: another panel or Cancel asks first
    page.fill("#form-panel input[name=name]", "changed")
    press(row_button(LONG_NAME, "history"))
    page.wait_for_timeout(400)
    if dialogs != ["confirm"] or not page.query_selector("#form-panel form"):
        bad(f"opening History over a changed form did not ask, or replaced it: {dialogs}")
    answer["accept"] = True
    page.click("#form-cancel")
    page.wait_for_timeout(300)
    if dialogs != ["confirm", "confirm"] or page.query_selector("#form-panel form"):
        bad(f"Cancel on a changed form did not ask, or kept it: {dialogs}")
    if active() != row_button(LONG_NAME, "more"):   # (3.10.0: Edit is in its More menu)
        bad(f"Cancel did not give the focus back to the row's More: {active()!r}")

    history_tab_checks(page, bad, active, row_button, press)

    # Shift+Tab leaves an operator's console (Tab goes to the device)
    press(row_button("short", "console"))
    page.wait_for_selector("#term .xterm")
    page.wait_for_timeout(500)
    if active() != "xterm-helper-textarea":
        bad(f"the console in view did not take the focus: {active()!r}")
    page.keyboard.press("Shift+Tab")
    if active() == "xterm-helper-textarea":
        bad("Shift+Tab did not leave the console")
    # the typing hint is for the text view only
    hint = "document.querySelector('#form-panel [data-text-only]').hidden"
    if page.evaluate(hint):
        bad("the typing hint is hidden in the text view")
    page.click("#form-panel [data-term-mode]")
    if not page.evaluate(hint):
        bad("the typing hint is still shown in the hex view")
    page.click("#form-panel [data-term-mode]")
    if page.evaluate(hint):
        bad("the typing hint did not come back in the text view")
    page.click("#console-close")

    # a console whose mapping restarts says so and connects again (to the new runner)
    screen = ("() => { const b = document.getElementById('term')._term.buffer.active; "
              "let s = ''; for (let i = 0; i < b.length; i++) "
              "s += b.getLine(i).translateToString(true) + '\\n'; return s; }")
    press(row_button(LONG_NAME, "console"))
    page.wait_for_selector("#term .xterm")
    page.wait_for_timeout(500)
    press(row_button(LONG_NAME, "restart"))
    for text in ("the mapping stopped or restarted: connecting again", "connected again"):
        if not until(f"() => ({screen})().includes({json.dumps(text)})"):
            bad(f"a restart did not show {text!r} in the console: {page.evaluate(screen)!r}")
    page.click("#console-close")
    # the console text encoding: a code page's bytes shown and typed as its characters
    from ser2netweb.config import console_charset
    decoded = page.evaluate("cs => decodeBytes(new Uint8Array([0xDE, 0xDD, 0x20, 0xB0, 0x41]), cs)",
                            console_charset("iso-8859-9"))
    typed = page.evaluate("cs => Array.from(encodeText('şİ°A€', cs))", console_charset("cp857"))
    if decoded != "Şİ °A" or typed != list("şİ".encode("cp857")) + [0xF8, 0x41, 0x3F]:
        bad(f"console text encoding: {decoded!r}, {typed!r}")

    # a save says so, and the focus goes back to the row
    short_edit = row_button("short", "edit")
    press(short_edit)
    page.wait_for_selector("#form-panel form")
    page.click("#form-panel button[type=submit]")
    if not until("() => document.getElementById('ui-status').textContent.includes('“short” applied.')"):
        bad("a save was not confirmed")
    page.wait_for_timeout(300)
    if active() != row_button("short", "more"):   # (3.10.0: Edit is in its More menu)
        bad(f"after a save the focus is not on the row's More: {active()!r}")

    bootloader_checks(page, bad, row_button, press, until)

    # a failed action is shown (a copy can't run while its original holds the serial port)
    press(row_button("short", "copy"))
    if not until("() => document.getElementById('ui-status').textContent.includes('Copied as')"):
        bad("Copy was not confirmed")
    page.wait_for_selector("#mappings tr:has-text('short (copy)')")
    press(row_button("short (copy)", "run"))
    if not until("() => document.getElementById('ui-alert').textContent.trim().length > 0"):
        status = page.evaluate("document.getElementById('ui-status').textContent.trim()")
        bad(f"a failed Start showed nothing (the status line: {status!r})")
    press(row_button("short (copy)", "delete"))   # hx-confirm: accepted
    page.wait_for_function("() => !document.querySelector('#mappings').textContent.includes('short (copy)')")
    page.evaluate("document.querySelectorAll('#ui-alert .dismiss').forEach(b => b.click())")

    # no answer at all: "can't be reached", the table marked; gone with the next answer
    page.route("**/api/status*", lambda r: r.abort())
    if not until("() => document.querySelector('#mappings.stale') && "
                 "document.getElementById('ui-alert').textContent.includes('can’t be reached')"):
        bad("a lost connection was not shown")
    page.unroute("**/api/status*")
    if not until("() => !document.querySelector('#mappings.stale') && "
                 "!document.getElementById('ui-alert').textContent.trim()"):
        bad("the lost-connection note stayed after the server answered again")

    # an ended session: a lasting note with a sign-in link; signing in (another tab) clears it
    # (the session cookie's name carries the port: ser2netweb/web/proxy.py cookie_name)
    ctx.clear_cookies(name=next(c["name"] for c in ctx.cookies()
                                if c["name"].startswith("ser2net_session")))
    if not until("() => document.querySelector('#mappings.stale') && "
                 "document.querySelector('#ui-alert a[href=\"/login\"]')"):
        bad("an ended session was not shown with a sign-in link")
    other = new_page(ctx)
    sign_in(other)
    other.close()
    if not until("() => !document.querySelector('#mappings.stale') && "
                 "!document.getElementById('ui-alert').textContent.trim()"):
        bad("the session note stayed after signing in again")

    # bulk actions act on the ticked rows shown, ask first, and clear the selection after;
    # a filter that matches nothing says so
    js_click = "sel => document.querySelector(sel).click()"
    count = "document.querySelector('[data-bulk-count]').textContent"
    page.evaluate("document.querySelector('#mappings tr[data-mid] .row-select').click()")  # LONG_NAME
    page.fill("[data-filter-text]", "short")
    if "1 more hidden" not in page.evaluate(count):
        bad(f"a ticked row the filter hides is not counted as left out: {page.evaluate(count)!r}")
    page.evaluate(js_click, "[data-select-shown]")
    short = page.evaluate("document.querySelector('#mappings tr[data-mid]:not([hidden])').getAttribute('data-mid')")
    if not page.evaluate(f"document.getElementById('m-{short}-select').checked"):
        bad("“Select all shown” did not tick the row shown")
    posts = []
    page.on("request", lambda r: r.url.endswith("/api/mappings/bulk") and posts.append(r.post_data))
    answer["accept"], del_messages = False, len(messages)
    page.evaluate(js_click, "[data-bulk-action=restart]")
    page.wait_for_timeout(300)
    asked = messages[del_messages:]
    n = int(page.evaluate(f"document.querySelector('tr[data-mid=\"{short}\"]').getAttribute('data-clients')"))
    want = ("Restart 1 mapping", f"{n} connected client" if n else "?",
            "1 selected mapping hidden")
    if not asked or not all(t in asked[0] for t in want):
        bad(f"the bulk restart did not ask with the counts ({n} clients): {asked}")
    if posts:
        bad("a dismissed bulk restart was sent")
    answer["accept"] = True
    page.evaluate(js_click, "[data-bulk-action=restart]")
    if not until("() => document.querySelector('[data-bulk]').hidden"):
        bad("the selection was not cleared after the bulk action")
    if len(posts) != 1 or f"ids={short}" not in (posts[0] or "") or posts[0].count("ids=") != 1:
        bad(f"the bulk action did not send just the row shown: {posts}")
    page.fill("[data-filter-text]", "no-such-mapping-zzz")
    if not page.query_selector("#mappings tr.no-match button[data-filter-clear]"):
        bad("a filter matching nothing does not say so in the table")
    page.click("#mappings tr.no-match button[data-filter-clear]")
    if page.query_selector("#mappings tr.no-match") or page.input_value("[data-filter-text]"):
        bad("“Show all” did not clear the filter")

    # Turkish names: what is typed is folded as the rows are (İ/I/ı/i one letter, no
    # accents), names sort in the page's language with numbers as numbers, and the filter
    # comes back as it was typed
    shown_names = ("Array.from(document.querySelectorAll('#mappings tr[data-mid]:not([hidden])'))"
                   ".map(r => r.getAttribute('data-name'))")
    for typed in ("istanbul HAT", "İSTANBUL", "ıstanbul"):
        page.fill("[data-filter-text]", typed)
        if sorted(page.evaluate(shown_names)) != ["istanbul hat 2", "İSTANBUL Hat 10"]:
            bad(f"the search {typed!r} does not find the İstanbul rows: {page.evaluate(shown_names)}")
    page.select_option("[data-sort]", "name")
    if page.evaluate(shown_names) != ["istanbul hat 2", "İSTANBUL Hat 10"]:
        bad(f"sorted by name, Hat 2 is not before Hat 10: {page.evaluate(shown_names)}")
    page.reload()
    page.wait_for_selector("#mappings table")
    if page.input_value("[data-filter-text]") != "ıstanbul":
        bad(f"the filter came back as {page.input_value('[data-filter-text]')!r}, not as typed")
    page.fill("[data-filter-text]", "")
    page.select_option("[data-sort]", "")
    problems.extend(f"feedback: browser error: {e}" for e in errors)
    ctx.close()


# a classic ser2net.yaml for the import preview (long names, held, open and limited ones)
# and the form round trip of an imported close-on string the text box can't show
CLASSIC = ("connection: &" + LONG_NAME.lower() + "\n"
           "  accepter: telnet(rfc2217),mux,certauth,ssl,tcp,{p1}\n"
           "  connector: serialdev," + BY_ID + ",19200 EVEN 8DATABITS 1STOPBIT\n"
           "  options:\n"
           "    remaddr: 10.11.12.0/24,4000;10.11.13.0/24\n"
           "connection: &roundtrip\n"
           "  accepter: tcp,127.0.0.1,{p2}\n"
           "  connector: serialdev,/dev/ttyUSB9\n"
           "  enable: off\n"
           "  options:\n"
           "    closeon: 'ctrl-a\\001nil\\000'\n"
           "    banner: 'Port \\N\\r\\n'\n"
           "rotator: &r\n"
           "  accepter: tcp,4999\n"
           "  connections: [ roundtrip ]\n")


# The console's parts (xterm.js 6): the columns FitAddon chose end where the scrollbar
# begins (the addon leaves room for one as wide as xterm.js draws it), all inside #term.
CONSOLE_JS = r"""() => {
  const el = document.getElementById('term'), term = el._term, bad = [];
  const box = sel => { const n = el.querySelector(sel); return n && n.getBoundingClientRect(); };
  const outer = el.getBoundingClientRect(), screen = box('.xterm-screen');
  const bar = box('.xterm-scrollable-element > .scrollbar.vertical');
  if (!bar) return ['no scrollbar of xterm.js (.xterm-scrollable-element > .scrollbar.vertical)'];
  if (Math.round(bar.width) !== 14) bad.push(`the scrollbar is ${bar.width}px wide, FitAddon leaves 14`);
  if (screen.right > bar.left + 1) bad.push(`the last column is under the scrollbar (${screen.right} > ${bar.left})`);
  if (bar.right > outer.right + 1 || screen.left < outer.left - 1 || screen.bottom > outer.bottom + 1)
    bad.push('the console sticks out of its box');
  const cell = screen.width / term.cols, free = bar.left - screen.right;
  if (free >= cell + 1) bad.push(`room for ${Math.floor(free / cell)} more column(s) left of the scrollbar`);
  if (term.rows < 10) bad.push(`${term.rows} rows`);
  return bad;
}"""


def console_checks(browser, base, problems):
    """Scrolling in the console (xterm.js draws its scrollbar itself since 6.0), with a
    mouse and with a finger, and the hex view's heading. The lines are written into the
    terminal here: no device has to send them."""
    def bad(what):
        problems.append(f"console: {what}")

    back = ("() => { const b = document.getElementById('term')._term.buffer.active; "
            "return b.baseY - b.viewportY; }")
    fill = ("() => new Promise(done => document.getElementById('term')._term.write("
            "Array.from({length: 300}, (_, i) => 'line ' + i).join('\\r\\n'), done))")
    rect = ("() => { const b = document.getElementById('term').getBoundingClientRect(); "
            "return [b.left, b.top, b.width, b.height]; }")
    errors = []

    def open_console(ctx):
        page = new_page(ctx)
        page.on("console", lambda m: m.type == "error" and errors.append(m.text))
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{base}/login")
        page.fill("input[name=username]", USER)
        page.fill("input[name=password]", PASSWORD)
        page.click("button[type=submit]")
        page.wait_for_url(f"{base}/")
        page.wait_for_selector("#mappings table")
        row = page.locator("#mappings tr", has_text="short").first
        button = row.locator("button[id$='-console']").first.get_attribute("id")
        page.wait_for_function(
            "id => { const b = document.getElementById(id);"
            " if (!b || b.closest('.htmx-added, .htmx-settling')) return false;"
            " b.click(); return true; }", arg=button)
        page.wait_for_selector("#term .xterm-screen")
        page.wait_for_timeout(500)
        return page

    def scrolled(page, least, most, what):
        page.wait_for_timeout(700)   # a wheel scrolls smoothly
        n = page.evaluate(back)
        if not least <= n <= most:
            bad(f"{what} scrolled {n} lines back, not {least}..{most}")
        page.evaluate("() => document.getElementById('term')._term.scrollToBottom()")
        page.wait_for_timeout(200)

    # a mouse: the wheel, the scrollbar's slider, the keyboard
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = open_console(ctx)
    page.evaluate(fill)
    left, top, width, height = page.evaluate(rect)
    page.mouse.move(left + width / 2, top + height / 2)
    for _ in range(4):
        page.mouse.wheel(0, -100)
        page.wait_for_timeout(80)
    scrolled(page, 6, 40, "four wheel steps")
    slider = page.evaluate(
        "() => { const s = document.querySelector('#term .scrollbar.vertical'), "
        "r = s.querySelector('.slider').getBoundingClientRect(); return [s.className, "
        "getComputedStyle(s).opacity, r.left + r.width / 2, r.top + r.height / 2, r.height]; }")
    if "invisible" in slider[0] or slider[1] != "1":
        bad(f"the scrollbar isn't shown under the pointer: {slider[:2]}")
    page.mouse.move(slider[2], slider[3])
    page.mouse.down()
    page.mouse.move(slider[2], slider[3] - 60, steps=4)
    page.mouse.up()
    scrolled(page, 20, 275, "dragging the scrollbar")
    page.evaluate("() => document.getElementById('term')._term.focus()")
    page.keyboard.press("Shift+PageUp")
    scrolled(page, 10, 40, "Shift+PageUp")
    # the hex view: the note and the heading, each on a line of its own
    page.click("#form-panel [data-term-mode]")
    page.wait_for_function("() => document.getElementById('term')._term.buffer.active"
                           ".getLine(1).translateToString(true).includes('text')", timeout=5000)
    lines = page.evaluate(
        "() => { const b = document.getElementById('term')._term.buffer.active; "
        "return [0, 1, 2].map(i => b.getLine(i).translateToString(true)); }")
    if not ("time zone" in lines[0] and lines[1].lstrip().startswith("time")
            and lines[1].rstrip().endswith("text") and not lines[2].strip()):
        bad(f"the hex view's heading at 1280 px: {lines}")
    page.click("#console-close")
    ctx.close()

    # a finger (a phone): a drag scrolls the lines by its length, not the page; at the
    # first line the same drag scrolls the page
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True,
                              is_mobile=True)
    page = open_console(ctx)
    page.evaluate(fill)
    page.evaluate("() => document.getElementById('term').scrollIntoView({block: 'center'})")
    page.wait_for_timeout(300)
    cdp = ctx.new_cdp_session(page)

    def drag(x, y, dy):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for i in range(1, 11):
            cdp.send("Input.dispatchTouchEvent",
                     {"type": "touchMove", "touchPoints": [{"x": x, "y": y + dy * i / 10}]})
            page.wait_for_timeout(30)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.wait_for_timeout(500)

    left, top, width, height = page.evaluate(rect)
    cell = page.evaluate("() => { const t = document.getElementById('term'); return "
                         "t.querySelector('.xterm-screen').clientHeight / t._term.rows; }")
    at = page.evaluate("scrollY")
    drag(left + width / 2, top + 100, 200)
    n, moved = page.evaluate(back), page.evaluate("scrollY") - at
    # (Chromium leaves out the first pixels of a drag: its touch slop)
    if not 0.6 * 200 / cell <= n <= 200 / cell + 1 or moved:
        bad(f"a 200 px drag scrolled {n} lines (a line is {cell} px) and the page {moved} px")
    page.evaluate("() => document.getElementById('term')._term.scrollToTop()")
    page.wait_for_timeout(200)
    at = page.evaluate("scrollY")
    drag(left + width / 2, top + 100, 150)
    if page.evaluate("scrollY") >= at:
        bad("a drag down at the console's first line did not scroll the page")
    problems.extend(f"console @390: {b}" for b in page.evaluate(CONSOLE_JS))
    ctx.close()
    problems.extend(f"console: browser error: {e}" for e in errors)


def can_checks(browser, base, problems, config_path):
    """The CAN bus page against two buses on one simulated bus (demo_can_buses: the second
    sends a periodic list), in a browser context of its own (a send to a stopped bus is
    refused on purpose: its failed request is expected; a script error is not)."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
    page = new_page(ctx)
    errors = []
    page.on("console", lambda m: m.type == "error" and not m.text.startswith(
        "Failed to load resource") and errors.append(m.text))
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    trace = "document.querySelector('[data-can-page]')._trace"
    shown_ids = ("() => [...document.querySelectorAll('.trace-spacer .trace-row:not([hidden])')]"
                 ".map(r => [r.className, r.querySelector('.c-id').textContent,"
                 " r.querySelector('.c-time').textContent])")

    def bad(what):
        problems.append(f"CAN: {what}")

    def until(js, ms=20000, arg=None):
        try:
            page.wait_for_function(js, arg=arg, timeout=ms)
            return True
        except Exception:
            return False

    def kept():
        return page.evaluate(f"() => {trace}.kept()")

    def post(path, body):
        token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")
        r = page.request.post(base + "/api/can" + path, data=json.dumps(body),
                              headers={"Content-Type": "application/json", "X-CSRF-Token": token})
        return r.status, r.json()

    def bus_config():
        return {b["id"]: b for b in running(page, base).get("can_buses", [])}

    page.goto(f"{base}/login")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(f"{base}/")
    lab = CAN_IDS[0]
    page.goto(f"{base}/lang/en?next=/can/{lab}")
    # (the rest-bus simulation of can_tools_setup sends ~80 frames/s: a frame would leave
    # the trace's view before the checks below see it)
    post(f"/buses/{CAN_IDS[1]}/restbus/stop", {})

    # the frames of the other bus's periodic list arrive, newest at the bottom
    if not until(f"() => {trace} && {trace}.kept() > 10"):
        bad("no frames arrived in the trace")
    if not until(f"() => ({shown_ids})().some(r => r[1] === '123')"):
        bad("the trace shows no frame 123")
    if "live" not in page.locator("[data-trace-conn]").inner_text():
        bad(f"the trace is not live: {page.locator('[data-trace-conn]').inner_text()}")

    # a frame from the Transmit tab: its result, and the trace shows it as sent here
    page.click("#tab-transmit")
    page.fill("#send-id", "1A0")
    page.fill("#send-data", "DE AD BE EF")
    page.click("#send-go")
    if not until("() => document.querySelector('[data-send-results] li')", 10000):
        bad("sending gave no result")
    elif "sent" not in page.locator("[data-send-results] li").first.inner_text():
        bad(f"the frame was not sent: {page.locator('[data-send-results] li').first.inner_text()}")
    page.fill("#send-data", "01 02 03 04 05 06 07 08 09")
    note = page.locator("[data-send-check]").inner_text()
    results = page.locator("[data-send-results] li").count()
    page.click("#send-go")
    page.wait_for_timeout(800)
    if "at most 8 bytes" not in note or page.locator("[data-send-results] li").count() != results:
        bad(f"9 bytes on a classic bus: {note!r}, sent anyway")
    page.click("#tab-trace")
    # (by the trace's ID filter: the other bus's periodic list adds ~12 rows a second, and
    # the frame leaves the rows drawn ~3 s after it came, before a slow machine looks)
    page.fill("#trace-filter", "1A0")
    if not until(f"() => ({shown_ids})().some(r => r[1] === '1A0' && r[0].includes('tx'))", 10000):
        bad("the sent frame is not in the trace as sent by this adapter")
    page.fill("#trace-filter", "")

    # a burst: 4000 frames at once; the page draws only the rows in view and stays usable.
    # The simulated bus carries them only as fast as this machine passes them on (under
    # load a few hundred a second: the bus idles between them), so they may wait longer
    # than the bus's max_age_ms (5 s), which would give the rest up (counted as expired);
    # this checks the page, so they wait as long as the check does. Then every one of them
    # is in the trace, once; the message says where those that are not went.
    sender, burst_ids = CAN_IDS[1], "200-32B"

    def in_trace(least=0):
        """The frames with the burst's identifiers in the trace (and loss notes), once at
        least `least` are there or after 10 s (by its ID filter, cleared again)."""
        page.fill("#trace-filter", burst_ids)
        until(f"() => {trace}.shown() >= {least}", 10000)
        n = page.evaluate(f"() => {trace}.shown()")
        page.fill("#trace-filter", "")
        return n

    def bus_status(bid):
        return page.request.get(f"{base}/api/can/buses/{bid}/status").json()

    before, before_ids, tx0 = kept(), in_trace(), bus_status(sender)["tx"]
    burst = [{"id": f"{0x200 + i % 300:X}", "data": f"{i % 256:02X}{i // 256:02X}",
              "max_age_ms": 120000} for i in range(4000)]
    st, out = post(f"/buses/{sender}/send", burst)
    summary = out.get("summary", {}) if st == 200 else {}
    if st != 200 or set(summary) - {"sent", "queued"}:
        bad(f"the burst was refused: {st} {summary or out}")
    most, slowest, end = 0, 0.0, time.time() + 60
    while time.time() < end and kept() < before + 4000:   # (the periodic list's frames too)
        t0 = time.time()
        most = max(most, page.evaluate("() => document.querySelectorAll('.trace-row').length"))
        slowest = max(slowest, time.time() - t0)
        page.wait_for_timeout(100)
    got = in_trace(before_ids + 4000) - before_ids
    if got != 4000:
        tx, lab_bus = bus_status(sender)["tx"], bus_status(lab)
        lost = sum(s["rx_lost"] for s in lab_bus["sessions"])
        bad(f"the burst: {got} of 4000 frames in the trace (sender: {tx['queued']} queued, "
            f"{tx['in_flight']} in flight, {tx['expired'] - tx0['expired']} expired, "
            f"{tx['failed'] - tx0['failed']} failed; receiver: adapter dropped "
            f"{lab_bus['totals']['dropped']}, streams lost {lost})")
    if most > 200:
        bad(f"{most} rows in the page for a burst of 4000 frames (only those in view belong there)")
    if slowest > 2:
        bad(f"the page did not answer for {slowest:.1f} s during the burst")
    following = ("() => { const s = document.querySelector('[data-trace-scroll]');"
                 " return s.scrollTop + s.clientHeight >= s.scrollHeight - 40; }")
    if not until(following, 3000):
        bad("the trace does not follow the newest frames")
    page.evaluate("() => { const s = document.querySelector('[data-trace-scroll]'); s.scrollTop = 0;"
                  " s.dispatchEvent(new Event('scroll')); }")
    page.wait_for_timeout(1500)
    if page.evaluate("() => document.querySelector('[data-trace-scroll]').scrollTop") > 40:
        bad("the trace jumped to the newest frames while scrolled up")

    # pause, filter, time columns (back at the newest frames: it follows them again)
    page.evaluate("() => { const s = document.querySelector('[data-trace-scroll]');"
                  " s.scrollTop = s.scrollHeight; s.dispatchEvent(new Event('scroll')); }")
    if not until(following, 3000):
        bad("scrolled back down, the trace does not follow the newest frames again")
    page.click("#trace-pause")
    k1 = kept()
    page.wait_for_timeout(1200)
    if kept() != k1:
        bad("paused, the trace still took frames")
    page.click("#trace-pause")
    if not until("() => [...document.querySelectorAll('.trace-row.lost')]"
                 ".some(r => r.textContent.includes('while paused'))", 5000):
        bad("no note of the frames that came while paused")
    page.fill("#trace-filter", "123")
    page.wait_for_timeout(400)
    rows = [r for r in page.evaluate(shown_ids) if "lost" not in r[0]]
    if not rows or any(r[1] != "123" for r in rows):
        bad(f"the filter 123 shows {sorted({r[1] for r in rows})}")
    page.select_option("#trace-time", "delta-id")
    page.wait_for_timeout(400)
    times = [r[2] for r in page.evaluate(shown_ids) if "lost" not in r[0]]
    # (123 comes every 100 ms; the one after the pause came later)
    if not times or not all(re.fullmatch(r"\+\d+\.\d{6}", t) for t in times[1:]) or \
            sum(t.startswith(("+0.0", "+0.1")) for t in times) < len(times) // 2:
        bad(f"the time since the same ID: {times[:5]}")
    page.fill("#trace-filter", "12x3")
    if page.evaluate("() => document.querySelector('#trace-filter').checkValidity()"):
        bad("a filter that is no identifier is taken")
    page.fill("#trace-filter", "123")
    with page.expect_download() as dl:
        page.click("#trace-save")
    lines = open(dl.value.path(), encoding="utf-8").read().splitlines()
    name = CAN_LONG
    if not lines or not all(re.fullmatch(r"\(\d+\.\d{6}\) " + name + r" 123#0102030405060708 R", ln)
                            for ln in lines):
        bad(f"saved as candump: {lines[:3]}")
    with page.expect_download() as dl:
        page.click("#trace-export")
    if "123#0102030405060708" not in open(dl.value.path(), encoding="utf-8").read():
        bad("the download of the ring has no frame 123")
    page.fill("#trace-filter", "")
    page.select_option("#trace-time", "abs")

    # identifiers: a byte that changed since the last refresh is marked
    page.click("#tab-ids")
    post(f"/buses/{CAN_IDS[1]}/send", {"id": "2A0", "data": "0011"})
    if not until("() => [...document.querySelectorAll('[data-ids-body] tr')]"
                 ".some(r => r.textContent.startsWith('2A0'))", 10000):
        bad("the identifiers have no 2A0")
    post(f"/buses/{CAN_IDS[1]}/send", {"id": "2A0", "data": "0012"})
    if not until("() => [...document.querySelectorAll('[data-ids-body] tr')]"
                 ".some(r => r.textContent.startsWith('2A0') && r.querySelector('.byte.chg'))", 10000):
        bad("the changed byte of 2A0 is not marked")

    # a lock shows in the header with its holder
    page.click("#tab-transmit")
    page.fill("#lock-note", "flashing the ECU")
    page.click("#lock-take")
    if not until("() => (document.querySelector('#can-header .can-lock') || {}).textContent"
                 "?.includes('flashing the ECU')", 8000):
        bad("the lock is not shown in the header")
    page.click("#lock-release")
    if not until("() => !document.querySelector('#can-header .can-lock')", 8000):
        bad("the released lock is still shown")

    # the form saved unchanged keeps every setting; a new bus needs the take-part choice
    stored = bus_config()[lab]
    page.goto(f"{base}/can/{lab}/edit")
    page.wait_for_function("() => document.querySelector('#can-adapter-pick').options.length > 1")
    with page.expect_response(lambda r: r.request.method == "PATCH") as saved:
        page.click("#can-form-save")
    if saved.value.status != 200:
        bad(f"saving the form unchanged answered {saved.value.status}")
    page.wait_for_url(f"{base}/can/{lab}")
    if bus_config()[lab] != stored:
        bad(f"an unchanged save changed the bus: {stored} -> {bus_config()[lab]}")
    page.goto(f"{base}/can/new")
    page.fill("input[name=name]", "ui-layout-new")
    page.select_option("select[name='adapter.backend']", "sim")
    page.fill("input[name='adapter.channel']:not([disabled])", "ui-layout-new")
    posted = []
    page.on("request", lambda r: r.method == "POST" and "/api/can/buses" in r.url and posted.append(r))
    page.click("#can-form-save")
    page.wait_for_timeout(500)
    if posted or not page.evaluate("() => document.querySelector("
                                   "'input[name=\"bus.listen_only\"]').matches(':invalid')"):
        bad("a new bus was sent without listen only / take part chosen")

    # the Signals tab: the database removed and uploaded again from the page; the frames
    # of the other bus's rest-bus simulation decoded at once; a traced frame's signals
    page.goto(f"{base}/can/{lab}#signals")
    if not until("() => document.querySelector('[data-sig-body] td.sig-value')"):
        bad("the Signals tab shows no decoded value")
    page.click("#db-" + re.sub(r"[^A-Za-z0-9_-]", "_", CAN_DB) + "-remove")
    if not until("() => document.querySelector('[data-dbs-body] tr.empty')", 10000):
        bad("the removed database is still listed")
    if not until("() => (document.querySelector('[data-sig-body] tr.empty') || {}).textContent"
                 "?.includes('No database is attached')", 10000):
        bad("without a database the Signals tab does not say so")
    folder = tempfile.mkdtemp(prefix="ui-layout-dbc-")
    path = os.path.join(folder, CAN_DB)
    from tests._can_db import DBC
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(DBC)
    page.set_input_files("#db-file", path)
    page.click("#db-send")
    if not until("() => (document.querySelector('[data-db-msg] .banner') || {}).textContent"
                 "?.includes('6 messages')", 20000):
        bad("the uploaded database's messages are not reported")
    post(f"/buses/{CAN_IDS[1]}/send", {"id": "100", "data": "05F4010100000000"})
    if not until("() => [...document.querySelectorAll('[data-sig-body] tr')].some(r =>"
                 " r.textContent.includes('Speed') && r.querySelector('.sig-value')"
                 ".textContent.includes('km/h'))", 20000):
        bad("after the upload the Signals tab shows no decoded Speed in km/h")
    shutil.rmtree(folder, ignore_errors=True)
    page.click("#tab-trace")
    post(f"/buses/{CAN_IDS[1]}/send", {"id": "100", "data": "05F4010100000000"})
    page.fill("#trace-filter", "100")
    page.wait_for_timeout(600)
    page.click("#trace-pause")
    rows = page.locator(".trace-spacer .trace-row:not([hidden]):not(.lost)")
    if rows.count():
        rows.last.click()
        if not until("() => (document.querySelector('[data-trace-detail]') || {}).textContent"
                     "?.includes('Speed = ')", 8000):
            bad("a traced frame's detail does not show its signals")
    else:
        bad("no frame 100 in the trace")
    page.click("#trace-pause")
    page.fill("#trace-filter", "")

    # a tool from the Tools tab: its job is listed with its state
    page.click("#tab-tools")
    page.select_option("#tool-pick", "sequence")
    page.fill("#tp-sequence-id", "101")
    page.fill("#tp-sequence-duration_s", "1")
    page.click("#tool-sequence-start")
    if not until("() => [...document.querySelectorAll('[data-jobs-list] .job-item')]"
                 ".some(c => c.textContent.includes('Counter check') && c.querySelector('.tag'))",
                 10000):
        bad("the counter check started from the page is not listed")

    # a capture armed in the Recording tab with an identifier trigger; the trigger frame
    # sent from the Transmit tab; the capture finishes by itself and its file is listed
    # (the set-up's armed capture and step-mode replay end first: a bus runs 4 jobs at most)
    page.goto(f"{base}/can/{lab}#recording")
    page.wait_for_selector("#cap-go")
    for kind, verb in (("captures", "stop"), ("replays", "stop")):
        r = page.request.get(base + f"/api/can/buses/{lab}/{kind}").json()
        for j in r.get(kind) or []:
            if j["state"] == "running":
                post(f"/buses/{lab}/{kind}/{j['id']}/{verb}", {})
    page.fill("#cap-label", "ui-capture")
    page.fill("#cap-pre", "2")
    page.fill("#cap-post", "1")
    page.select_option("#cap-start-kind", "frame")
    page.fill("#cap-start-id", "7A5")
    page.click("#cap-go")
    card = ("() => [...document.querySelectorAll('[data-rec-captures] .job-item')]"
            ".find(c => c.textContent.includes('ui-capture'))")
    if not until(f"() => ({card})()?.textContent.includes('armed')", 10000):
        bad(f"the armed capture is not listed: {page.locator('[data-cap-msg]').inner_text()!r}")
    page.click("#tab-transmit")
    page.fill("#send-id", "7A5")
    page.fill("#send-data", "C0 FF EE")
    page.click("#send-go")
    page.click("#tab-recording")
    if not until(f"() => ({card})()?.textContent.includes('done')"
                 f" && ({card})().querySelector('.rec-files a')", 20000):
        bad("the capture did not finish with a file after its trigger frame")
    else:
        name = page.evaluate(f"() => ({card})().querySelector('.rec-files a').textContent")
        if not until("(n) => [...document.querySelectorAll('[data-rec-files] tr')]"
                     ".some(r => r.textContent.includes(n))", 10000, name):
            bad(f"the capture's file {name} is not in the files table")
        with page.expect_download() as dl:
            page.locator("[data-rec-files] tr", has_text=name).locator("a.btn").first.click()
        if "7A5#C0FFEE" not in open(dl.value.path(), encoding="utf-8").read():
            bad("the capture's file has no trigger frame 7A5#C0FFEE")
    with page.expect_download() as dl:
        page.click("#rec-x-download")
    if "7A5#C0FFEE" not in open(dl.value.path(), encoding="utf-8").read():
        bad("the flight recorder's download has no frame 7A5")

    # the History tab's own tabs (Sessions / Events) keep the bus's History tab shown, and
    # the Log tab loads the bus's log when it is shown
    page.goto(f"{base}/can/{lab}#history")
    page.wait_for_selector("#panel-history [data-h-sessions]")
    page.click("#panel-history [data-h-tab=events]")
    page.wait_for_timeout(300)
    state = page.evaluate("() => [document.getElementById('panel-history').hidden,"
                          " document.querySelector('#panel-history [data-h-view=events]').hidden,"
                          " document.getElementById('tab-history').getAttribute('aria-selected')]")
    if state != [False, False, "true"]:
        bad(f"Events in the History tab: panel hidden, events hidden, tab chosen = {state}")
    page.click("#tab-log")
    if not until("() => document.querySelector('#can-log .tab-tools')", 8000):
        bad("the Log tab did not load the bus's log")
    # shown again: the log is asked for once (refreshTab reaches its loader only, not a
    # second time through the Refresh button inside it); its 5-second refreshes don't count
    page.evaluate("() => { window.__canLog = []; document.addEventListener('htmx:beforeRequest',"
                  " e => { const c = e.detail.requestConfig;"
                  " if (e.detail.elt.closest && e.detail.elt.closest('#can-log'))"
                  " window.__canLog.push(c && c.triggeringEvent ? c.triggeringEvent.type"
                  " : 'every 5s'); }); }")
    page.click("#tab-clients")
    page.click("#tab-log")
    page.wait_for_timeout(1500)
    asked = page.evaluate("() => window.__canLog.filter(t => t !== 'every 5s')")
    if asked != ["refreshTab"]:
        bad(f"showing the Log tab again asked for the bus's log as {asked}, not once")

    # a stopped bus: the trace waits (no refused connection), a send says why
    page.goto(f"{base}/can/{CAN_IDS[3]}#transmit")
    page.wait_for_selector("#send-id")
    if "not running" not in page.locator("[data-trace-conn]").inner_text():
        bad(f"a stopped bus's trace says {page.locator('[data-trace-conn]').inner_text()!r}")
    page.fill("#send-id", "123")
    page.click("#send-go")
    if not until("() => (document.querySelector('[data-send-results] li') || {})"
                 ".textContent?.includes('not running')", 8000):
        bad("a send to a stopped bus did not say it is not running")
    ctx.close()
    problems.extend(f"CAN page: {e}" for e in errors)


def threads_of(pid, wait_s=1.0):
    """Linux: a process's threads as [state, kernel wait channel, CPU ticks used over
    wait_s] (busiest first), for a failure's message: what a node that does not answer is
    doing. "" elsewhere."""
    base = f"/proc/{pid}/task"
    if not os.path.isdir(base):
        return ""

    def ticks():
        out = {}
        for tid in os.listdir(base):
            try:
                with open(f"{base}/{tid}/stat", encoding="ascii") as fh:
                    f = fh.read().rsplit(")", 1)[1].split()
                with open(f"{base}/{tid}/wchan", encoding="ascii") as fh:
                    wchan = fh.read().strip()
                out[tid] = (f[0], wchan, int(f[11]) + int(f[12]))
            except (OSError, IndexError, ValueError):
                pass
        return out

    first = ticks()
    time.sleep(wait_s)
    second = ticks()
    rows = sorted(((second[t][2] - first[t][2], second[t][0], second[t][1])
                   for t in second if t in first), reverse=True)
    return f"{len(rows)} threads (cpu ticks, state, wchan): {rows[:20]}"


def running(page, url, config_path="", key=""):
    """The mappings and CAN buses as they run (a change of one is live until it is saved as
    default: ser2netweb/live.py, so config.json does not have it): {"mappings", "can_buses"}
    of this node through the page's session (the mappings export), of a peer (`key`: the
    cluster key) through its mapping-data, for the mappings its config.json names."""
    if not key:
        return page.request.get(url + "/settings/config/export").json()
    with open(config_path, encoding="utf-8") as fh:
        ids = [m["id"] for m in json.load(fh)["mappings"]]
    return {"mappings": [page.request.get(f"{url}/api/cluster/mapping-data?mid={i}",
                                          headers={"X-Cluster-Key": key}).json()["mapping"]
                         for i in ids]}


def preview_import(page, base, text, mode="merge"):
    """Upload a mappings file through the Settings import form; the preview is shown."""
    page.goto(f"{base}/settings#import")
    form = page.locator("form[action='/settings/config/import']")
    form.locator("input[name=file]").set_input_files(
        files=[{"name": "ser2net.yaml", "mimeType": "text/plain", "buffer": text.encode()}])
    form.locator(f"input[name=mode][value={mode}]").check()
    with page.expect_navigation():
        form.locator("button[type=submit]").click()
    page.wait_for_selector("table.import-preview")


def import_round_trip(browser, base, problems, config_path):
    """An imported close-on string with a NUL and a banner with CR/LF survive saving the
    mapping form in a real browser (which sends a NUL back as U+FFFD, without CR/LF)."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = new_page(ctx)
    page.goto(f"{base}/login")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(f"{base}/")
    preview_import(page, base, CLASSIC.format(p1=free_port(), p2=free_port()))
    with page.expect_navigation():
        page.locator("form[action='/settings/config/import/apply'] button[type=submit]").click()

    def stored():
        m = next(m for m in running(page, base)["mappings"] if m["name"] == "roundtrip")
        return m["options"]["closeon"], m["options"]["banner"], m["options"]["idle_timeout_s"]
    before = stored()
    if before[:2] != ("ctrl-a\x01nil\x00", "Port \\N\\r\\n"):
        problems.append(f"import round trip: imported as {before!r}")
    page.goto(f"{base}/")
    page.wait_for_selector("#mappings table")
    row_click(page.locator("#mappings tr", has_text="roundtrip").first, "Edit")
    page.wait_for_selector("#form-panel .form-head")
    sent = page.locator("#form-panel input[name=opt_closeon]").input_value()
    if sent != "ctrl-a\x01nil\ufffd":   # what the browser makes of it (and would send back)
        problems.append(f"import round trip: the close-on box holds {sent!r}")
    page.locator("#form-panel input[name=opt_idle_timeout_s]").fill("77")
    with page.expect_response(lambda r: r.url.endswith("/api/mappings/save")):
        page.locator("#form-panel button.primary[type=submit]").click()
    page.wait_for_timeout(500)
    after = stored()
    if after != before[:2] + (77,):
        problems.append(f"import round trip: saving the form stored {after!r} (was {before!r})")
    ctx.close()


def ops_checks(browser, base, problems, config_path):
    """A timed recording started and stopped in History's Trace files tab, and TLS files
    uploaded from the mapping form: their paths go into the form's fields, which is then
    unsaved."""
    from ser2netweb.web import selfsigned

    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = new_page(ctx)
    errors = []
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base}/login")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(f"{base}/")
    page.wait_for_selector("#mappings table")
    row = page.locator("#mappings tr", has_text=LONG_WORDS).first

    def until():
        with open(config_path, encoding="utf-8") as fh:
            m = next(m for m in json.load(fh)["mappings"] if m["name"] == LONG_WORDS)
        return m["options"].get("trace_until", 0)

    row.get_by_role("button", name="History", exact=True).click()
    page.get_by_role("tab", name="Trace files", exact=True).click()
    page.wait_for_selector("#form-panel #mh-traces #capture-form")
    page.select_option("#capture-minutes", "60")
    page.click("#capture-start")
    page.wait_for_selector("#form-panel #capture-stop")
    if not until() > time.time() + 3500:
        problems.append(f"timed recording: trace_until is {until()!r} after Record (1 hour)")
    if "capture.log" not in page.locator("#form-panel").inner_text():
        problems.append("timed recording: the panel doesn't name the capture file")
    page.click("#capture-stop")
    page.wait_for_selector("#form-panel #capture-stop", state="detached")
    if page.locator("#form-panel #mh-traces").is_hidden() or \
            not page.query_selector("#form-panel #mh-tab-traces[aria-selected=true]"):
        problems.append("timed recording: Stop now did not answer into the Trace files tab")
    if until():
        problems.append(f"timed recording: trace_until is {until()!r} after Stop now")

    row_click(row, "Edit")
    page.wait_for_selector("#form-panel form.mform")
    form = page.locator("#form-panel form.mform")
    if form.get_attribute("data-dirty") == "1":
        problems.append("TLS upload: the form is unsaved before anything was done")
    with tempfile.TemporaryDirectory() as tmp:
        cert, key = os.path.join(tmp, "up.pem"), os.path.join(tmp, "up.key")
        try:
            selfsigned.generate(cert, key, common_name="ui-upload")
        except selfsigned.CertError as e:  # neither cryptography nor openssl here
            print(f"(TLS upload not checked: {e})")
            ctx.close()
            return
        page.locator("#tls-upload-box summary").click()
        page.set_input_files("input[name=cert][form=tls-upload]", cert)
        page.set_input_files("input[name=key][form=tls-upload]", cert)   # not its key
        with page.expect_response(lambda r: r.url.endswith("/api/mappings/tls-upload")) as got:
            page.click("#tls-upload-send")
        if got.value.status != 400:
            problems.append(f"TLS upload: a certificate as its own key answered {got.value.status}")
        page.wait_for_selector("#ui-alert .banner.error")
        if form.locator("input[name=network_tls_cert]").input_value():
            problems.append("TLS upload: a refused upload filled in the path")
        page.set_input_files("input[name=key][form=tls-upload]", key)
        with page.expect_response(lambda r: r.url.endswith("/api/mappings/tls-upload")) as got:
            page.click("#tls-upload-send")
        if got.value.status != 204:
            problems.append(f"TLS upload: answered {got.value.status}")
        page.wait_for_function(
            "document.querySelector('#form-panel input[name=network_tls_cert]').value"
            ".indexOf('uploaded-') !== -1")
    paths = [form.locator(f"input[name={n}]").input_value()
             for n in ("network_tls_cert", "network_tls_key")]
    if not (paths[0].endswith("-cert.pem") and paths[1].endswith("-key.pem")):
        problems.append(f"TLS upload: the path fields hold {paths!r}")
    if form.get_attribute("data-dirty") != "1":
        problems.append("TLS upload: the form with the new paths doesn't count as unsaved")
    if page.locator("input[name=cert][form=tls-upload]").input_value():
        problems.append("TLS upload: the file input was not emptied")
    saved = next(m for m in running(page, base)["mappings"] if m["name"] == LONG_WORDS)
    if saved["network"]["tls_cert"]:
        problems.append("TLS upload: the upload changed the stored mapping before a save")
    problems.extend(f"ops: browser error: {e}" for e in errors
                    if not e.startswith(("Failed to load resource", "Response Status Error Code")))
    ctx.close()


def settings_checks(browser, base, problems, config_path):
    """The Settings forms in a browser (a context of its own): a refused form comes back
    filled in, at its own address (a reload loads the page, it doesn't post the form
    again), with its message focused; a new API token is on the page a redirect leads to,
    and a reload neither shows it again nor makes another; TR / EN after a save works."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 700})
    page = new_page(ctx)
    errors, sent = [], []
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    page.on("request", lambda r: r.resource_type == "document" and sent.append(
        (r.method, r.url[len(base):].split("#")[0])))

    def bad(what):
        problems.append(f"settings: {what}")

    def here():
        return page.evaluate("location.pathname + location.search + location.hash")

    def focused():
        try:   # (app.js gives it the focus once the page has loaded)
            page.wait_for_function("document.activeElement.matches('[data-feedback]')", timeout=3000)
        except Exception:
            pass
        return page.evaluate("(() => { const a = document.activeElement; const s = a && a.closest('section');"
                             " const r = a.getBoundingClientRect(); return a && a.matches('[data-feedback]') && s"
                             " ? [s.id, a.className, r.top >= 0 && r.bottom <= innerHeight] : null; })()")

    def token_hash():
        with open(config_path, encoding="utf-8") as fh:
            return json.load(fh).get("api_token_hash", "")

    page.goto(f"{base}/login")
    page.fill("input[name=username]", USER)
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(f"{base}/")

    # a refused form: shown again with what was typed, at /settings#oidc
    page.goto(f"{base}/settings")
    form = page.locator("form[action='/settings/oidc']")
    form.locator("input[name=oidc_enabled]").check()
    form.locator("input[name=oidc_issuer]").fill("http://idp.typed.example")
    form.locator("input[name=oidc_client_id]").fill("typed-client")
    form.locator("input[name=oidc_client_secret]").fill("typed-secret")
    with page.expect_navigation():
        form.locator("button[type=submit]").click()
    page.wait_for_load_state()
    if here() != "/settings#oidc":
        bad(f"a refused form's page is at {here()!r}, not /settings#oidc")
    if focused() != ["oidc", "banner error", True]:
        bad(f"a refused form's message is not focused in view: {focused()}")
    if page.locator("form[action='/settings/oidc'] input[name=oidc_issuer]").input_value() != \
            "http://idp.typed.example":
        bad("the refused OIDC form lost what was typed")
    del sent[:]
    page.reload()
    page.wait_for_load_state()
    if sent != [("GET", "/settings")] or page.query_selector("[data-feedback]"):
        bad(f"reloading a refused form's page did not just load the page: {sent}")

    # a new API token: on the page the redirect leads to; a reload shows (and makes) no other
    del sent[:]
    with page.expect_navigation():
        page.locator("form[action='/settings/api-token'] button.primary").click()
    page.wait_for_load_state()
    box = page.query_selector("#api-token .token-box")
    if here() != "/settings#api-token" or box is None:
        bad(f"no new token on the page after Generate token ({here()!r})")
    if [m for m, _u in sent] != ["POST", "GET"]:
        bad(f"Generate token was not answered with a redirect: {sent}")
    if focused() != ["api-token", "banner ok", True]:
        bad(f"the new token's message is not focused in view: {focused()}")
    stored = token_hash()
    del sent[:]
    page.reload()
    page.wait_for_load_state()
    # (the token's own box: other sections show commands to copy in boxes of that class)
    if sent != [("GET", "/settings")] or page.query_selector("#api-token .token-box") \
            or token_hash() != stored:
        bad(f"reloading the new token's page posted again or showed it again: {sent}")

    # TR / EN right after a save: the page in Turkish (it used to be a plain 405)
    with page.expect_navigation():
        page.locator("form[action='/settings/api-token'] button[formaction='/settings/api-token/role']").click()
    with page.expect_navigation():
        page.click(".lang-switch a[hreflang=tr]")
    page.wait_for_load_state()
    if not page.url.endswith("/settings") or page.evaluate("document.documentElement.lang") != "tr":
        bad(f"TR after a save led to {page.url}")
    page.goto(f"{base}/lang/en?next=/settings")
    problems.extend(f"settings: browser error: {e}" for e in errors
                    if "Failed to load resource" not in e)
    ctx.close()


def skip(why):
    if REQUIRED:
        raise AssertionError(f"SER2NETWEB_UI_TESTS=1 but {why}")
    print(f"SKIP browser layout test: {why} "
          "(pip install playwright && python -m playwright install chromium)")


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return skip("Playwright is not installed")

    key = "ui-layout-key"
    ui_a, ui_b, raw_a = free_port(), free_port(), free_port()
    users = [{"username": USER, "password_hash": hash_password(PASSWORD), "role": "admin",
              "pwd_version": 1}]
    node_b = {"admin_ui": {"bind_ip": "127.0.0.1", "port": ui_b}, "users": users,
              "cluster": {"enabled": True, "key": key, "discovery_port": free_port(),
                          "advertise_ip": "127.0.0.1"},
              "mappings": demo_mappings("B-", free_port()) + kitchen_sinks()}
    # a second (long-named) account: the Users table's row buttons + the set-password form
    # (with two-factor sign-in: its tag and the "Turn off 2FA" button too)
    others = [{"username": "night-shift.operator.building-b.east", "role": "operator",
               "password_hash": hash_password(PASSWORD), "pwd_version": 1,
               "totp_secret": "A" * 32}]
    # a long-named, expired REST API token: the token table
    tokens = [{"id": "0123456789abcdef", "name": "prometheus-scraper.building-b.east-wing",
               "sha256": "a" * 64, "role": "viewer", "created": 1700000000, "expires": 1700086400}]
    # a long instance name: the top bar, the tab title and the fleet view's row
    # a long sign-in notice (an unbroken word in it) with a link: the sign-in page
    notice = ("Bu sistem Örnek Sanayi A.Ş. bilgi işlem birimine aittir.\n"
              "Girişler, IP adresleri ve kullanıcı adları denetim için kaydedilir.\n"
              "https://intranet.example-industries.internal/kvkk/aydinlatma-metni/" + "x" * 80)
    node_a = {"admin_ui": {"bind_ip": "127.0.0.1", "port": ui_a,
                           "node_name": "Production line 1 · Hall B · east wing · cabinet 4",
                           "login_notice": notice,
                           "login_notice_url": "https://intranet.example.internal/kvkk"},
              "users": users + others,
              "api_tokens": tokens,
              "cluster": {"enabled": True, "key": key, "discovery_port": free_port(),
                          "peers": [f"127.0.0.1:{ui_b}"]},
              "mappings": demo_mappings("", raw_a) + kitchen_sinks() + [modbus_mapping(free_port())],
              "bootenv": demo_bootenv(),
              "can_buses": demo_can_buses(),
              # an archive destination with a long name and folder that can't be reached
              # (its status line too): Settings -> Traffic history -> Archive destinations
              "history": {"archive": {"destinations": [{
                  "id": "00000000000000a1", "protocol": "sftp",
                  "name": "Long-term archive · data centre B · rack 12 · cold storage",
                  "host": "archive-gateway.datacentre-b.example-industries.internal",
                  "username": "ser2netweb-production-line-1",
                  "folder": "/srv/archive/ser2netweb/production-line-1/hall-b/east-wing",
                  "credentials": {"password": "x"}, "format": "jsonl",
                  "can_format": "blf", "schedule": "daily"}]}}}
    nodes = [start_node(node_a, backup=True), start_node(node_b)]
    clients, problems, browser_errors = [], [], []
    base = f"http://127.0.0.1:{ui_a}"
    try:
        assert wait_port(ui_a) and wait_port(ui_b) and wait_port(raw_a), "nodes did not start"
        for _ in range(3):  # peer chips in the Clients cell
            clients.append(socket.create_connection(("127.0.0.1", raw_a), timeout=5))

        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as e:  # browser binary not downloaded
                return skip(f"Playwright's Chromium is not available ({type(e).__name__})")
            page = new_page(browser, viewport={"width": 1280, "height": 900})
            # (the address with the message: "status of 500" alone names no request)
            page.on("console", lambda m: m.type == "error" and browser_errors.append(
                f"{m.text} ({(m.location or {}).get('url', '')})"))
            page.on("pageerror", lambda e: browser_errors.append(str(e)))

            for w in (1280, 390):
                page.set_viewport_size({"width": w, "height": 900})
                page.goto(f"{base}/login")
                page.wait_for_selector("#notice .notice-text")
                bad = page.evaluate(CHECK_JS)
                if not page.evaluate(
                        "() => { const n = document.querySelector('#notice'), "
                        "p = n.closest('.panel').getBoundingClientRect(), "
                        "r = n.getBoundingClientRect(); return n.scrollWidth <= n.clientWidth + 1 "
                        "&& r.left >= p.left - 1 && r.right <= p.right + 1; }"):
                    bad.append("the notice sticks out of its panel")
                problems.extend(f"sign-in page with a notice @{w}: {b}" for b in bad)
                print(f"sign-in page with a notice @{w}: {'OK' if not bad else 'problems'}")
            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto(f"{base}/login")
            page.fill("input[name=username]", USER)
            page.fill("input[name=password]", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_url(f"{base}/")
            can_tools_setup(page, base, problems)

            def shot(name):
                if ARTIFACTS:
                    os.makedirs(ARTIFACTS, exist_ok=True)
                    page.screenshot(path=os.path.join(ARTIFACTS, f"{name}.png"), full_page=True)

            def check(where):
                bad = page.evaluate(CHECK_JS)
                problems.extend(f"{where}: {b}" for b in bad)
                print(f"{where}: {'OK' if not bad else f'{len(bad)} problem(s)'}")
                shot(where.replace(" ", "_").replace("@", ""))

            def dashboard():
                page.goto(f"{base}/")
                page.wait_for_selector("#mappings table")
                page.wait_for_selector("#mappings .err-small")      # long serial errors shown
                page.wait_for_selector("#mappings .peer")           # client chips shown
                page.wait_for_function(
                    "() => (document.querySelector('#cluster') || {}).textContent?.includes('B-short')",
                    timeout=20000)

            def filter_row(where, sel, most=1):
                """At these widths the row fits on `most` lines: each select used to take a
                line of its own (and the search box was drawn white in the dark theme)."""
                r = page.evaluate(FILTER_ROW_JS, sel)
                if r is None:
                    problems.append(f"{where}: no {sel}")
                elif r["lines"] > most:
                    problems.append(f"{where}: {sel} takes {r['lines']} lines")
                elif r["searchBg"] != r["pageBg"]:
                    problems.append(f"{where}: the search box is drawn {r['searchBg']}, "
                                    f"the other fields {r['pageBg']}")

            def can_list():
                page.goto(f"{base}/can")
                page.wait_for_selector("#can-buses table")
                page.wait_for_selector("#can-buses .err-small")    # the missing adapter's error

            def can_bus(bid, tab=""):
                page.goto(f"{base}/can/{bid}" + (f"#{tab}" if tab else ""))
                page.wait_for_selector("#can-header .can-stats")
                ready = {"": "() => { const t = document.querySelector('[data-can-page]')._trace;"
                             " return t && t.rows() > 0; }",
                         "ids": "() => document.querySelector('[data-ids-body] td.ids-data')",
                         "transmit": "() => !document.querySelector('[data-periodic-body]')"
                                     ".textContent.includes('…')",
                         "settings": "() => true",
                         "clients": "() => document.querySelector('#can-clients table')",
                         "lending": "() => document.querySelector('[data-lend] .banner')",
                         "signals": "() => document.querySelector('[data-sig-body] td.sig-value')"
                                    " && document.querySelector('[data-dbs-body] td')",
                         "simulation": "() => document.querySelector('[data-rb-msgs] .rb-msg')",
                         "tools": "() => document.querySelectorAll('[data-jobs-list] .job-item')"
                                  ".length >= 2",
                         "diagnosis": "() => document.querySelector('[data-diag-list] .diag-item,"
                                      " [data-diag-list] .banner')",
                         "bittiming": "() => document.querySelector('[data-bt-form]')",
                         "recording": "() => document.querySelector('[data-rec-files] a')"
                                      " && document.querySelector('[data-rec-captures] .job-item')",
                         "replay": "() => document.querySelector('[data-rp-list] .job-item')"
                                   " && document.querySelector('[data-rp-files]"
                                   " option:not([value=\"\"])')",
                         # (the traffic history's tab: its sessions asked for and shown; a
                         # session row may say "Replay…" itself, the CAN replay being there)
                         "history": "() => { const b = document.querySelector('#panel-history"
                                    " [data-h-sessions]'); return b && (b.querySelector("
                                    "'tr.history-session') || b.textContent"
                                    " && !b.textContent.includes('…')); }",
                         "log": "() => document.querySelector('#can-log .tab-tools')"}[tab]
                page.wait_for_function(ready, timeout=20000)
                if tab == "signals":   # a plot of a signal's recent values
                    page.locator("[data-sig-body] tr input[type=checkbox]").first.check()
                    page.wait_for_selector(".sig-plot canvas")
                elif tab == "diagnosis":   # the health report
                    page.click("#health summary")
                    page.wait_for_selector("[data-health-body] table")
                elif tab == "bittiming":   # the settings of 500 kbit/s
                    page.fill("#bt-bitrate", "500000")
                    page.click("#bt-go")
                    page.wait_for_selector("[data-bt-rows] tr td")
                elif tab == "tools":   # a finished job's result in detail
                    page.locator("[data-jobs-list] .job-details summary").first.click()
                page.wait_for_timeout(300)

            def can_timeline():
                page.goto(f"{base}/can/timeline")
                # Show, clicked in the page in one go: the running timeline's card is drawn
                # again whenever its counts change (every 3 s), and a click that takes longer
                # on a slow machine finds its button replaced each time
                page.wait_for_function("() => { const b = document.querySelector("
                                       "'[data-tl-list] .job-item button[id$=\"-show\"]');"
                                       " if (!b) return false; b.click(); return true; }")
                page.wait_for_selector("[data-tl-rows] tr")
                page.click("#tl-add-rule")
                page.wait_for_timeout(300)

            def can_bittiming():
                page.goto(f"{base}/can/bittiming")
                page.select_option("#bt-controller", "fdcan")
                page.fill("#bt-dbitrate", "2000000")
                page.click("#bt-go")
                page.wait_for_selector("[data-bt-drows] tr td")
                page.wait_for_timeout(200)

            def open_view(button, name=LONG_NAME):
                row = page.locator("#mappings tr", has_text=name).first
                row_click(row, button)
                page.wait_for_selector("#form-panel .form-head")
                page.wait_for_timeout(300)

            for lang in ("en", "tr"):
                page.goto(f"{base}/lang/{lang}?next=/")
                for w in WIDTHS:
                    page.set_viewport_size({"width": w, "height": 900})
                    dashboard()
                    check(f"{lang} dashboard @{w}")
                    if w >= 1024:
                        filter_row(f"{lang} dashboard @{w}", "[data-mapping-tools]")
                    if w >= 1100:   # (3.10.0) a row's buttons on one line (3.11.0: the peers' too)
                        two = page.evaluate(ROW_LINES_JS)
                        problems.extend(f"{lang} dashboard @{w}: row buttons on two lines: {n}"
                                        for n in two)
                    can_list()
                    check(f"{lang} CAN buses @{w}")
                    if w >= 1100:   # (3.11.0) a CAN bus row's buttons on one line
                        two = page.evaluate(ROW_LINES_JS)
                        problems.extend(f"{lang} CAN buses @{w}: row buttons on two lines: {n}"
                                        for n in two)
                    can_bus(CAN_IDS[0])
                    check(f"{lang} CAN bus @{w}")
                    for tab, bid in (("signals", CAN_IDS[0]), ("simulation", CAN_IDS[1]),
                                     ("tools", CAN_IDS[0]), ("diagnosis", CAN_IDS[0]),
                                     ("bittiming", CAN_IDS[0]), ("recording", CAN_IDS[0]),
                                     ("history", CAN_IDS[0]), ("log", CAN_IDS[0]),
                                     ("replay", CAN_IDS[0])):
                        # (Replay last: its "Replay from the history…" opens the dialog next)
                        can_bus(bid, tab)
                        check(f"{lang} CAN bus {tab} @{w}")
                    # replay from the traffic history: its dialog, opened from the Replay tab
                    page.click("#rp-history")
                    page.wait_for_selector("dialog#history-replay[open]")
                    page.click("#hr-src-session")
                    page.wait_for_timeout(200)
                    check(f"{lang} CAN bus history replay @{w}")
                    page.click("#hr-cancel")
                    can_bittiming()
                    check(f"{lang} CAN bit timing @{w}")
                    can_timeline()
                    check(f"{lang} CAN timeline @{w}")
                    page.goto(f"{base}/settings/archive/00000000000000a1")
                    page.wait_for_selector("[data-archive-form] [data-archive-preview]")
                    page.wait_for_timeout(300)   # (the preview of the file name)
                    check(f"{lang} archive destinations @{w}")
                for w in (1024, 390):
                    page.set_viewport_size({"width": w, "height": 900})
                    for view in ("Console", "Edit", "History", "Bootloader"):
                        dashboard()
                        open_view(TR[view] if lang == "tr" else view)
                        if view == "Edit":   # (3.8.0) every group of its Bootloader part
                            page.wait_for_selector("#bootloader-form [data-be-path]")
                            page.evaluate("document.querySelectorAll('#bootloader-form "
                                          "details').forEach(d => { d.open = true; })")
                        if view == "Bootloader":   # the console's pane, open (stored data)
                            page.wait_for_selector("#bootenv-pane:not([hidden]) [data-be-act]")
                        if view == "History":  # its sessions, then its events (a row may
                            # say "Replay…": the serial Replay box is in the tab's slot)
                            page.wait_for_function(
                                "() => { const b = document.querySelector('#form-panel"
                                " [data-h-sessions]'); return b && (b.querySelector("
                                "'tr.history-session') || !b.textContent.includes('…')); }")
                            page.click("#form-panel [data-h-tab=events]")
                            page.wait_for_function(
                                "() => { const b = document.querySelector('#form-panel"
                                " [data-h-events]'); return b && (b.querySelector('tr.h-ev')"
                                " || !b.textContent.includes('…')); }")
                            check(f"{lang} history view @{w}")
                            # its other tabs: the log, the trace files (the long-named
                            # mapping's: rotated files with long names)
                            for tab, ready in (("log", "#mh-log .tab-tools"),
                                               ("traces", "#mh-traces #traces-refresh")):
                                page.click(f"#mh-tab-{tab}")
                                page.wait_for_selector(f"#form-panel {ready}")
                                page.wait_for_timeout(300)
                                check(f"{lang} history {tab} tab @{w}")
                            continue
                        if view == "Console":  # xterm.js opened the console and FitAddon sized it
                            page.wait_for_selector("#term .xterm-screen")
                            cols = page.evaluate("() => document.getElementById('term')._term.cols")
                            if not cols or cols < 20:
                                problems.append(f"{lang} console @{w}: {cols} columns")
                            problems.extend(f"{lang} console @{w}: {b}"
                                            for b in page.evaluate(CONSOLE_JS))
                        check(f"{lang} {view.lower()} view @{w}")
                    dashboard()  # the points editor's fields, and a test read's answer
                    open_view(TR["Edit"] if lang == "tr" else "Edit", MODBUS_NAME)
                    page.click("#form-panel [data-points-mode]")
                    page.wait_for_selector("#form-panel .point-row")
                    if page.locator("#form-panel .point-row").count() != 4:
                        problems.append(f"{lang} points editor @{w}: not one box per point")
                    page.click("#form-panel [hx-post$='/modbus-read']")
                    page.wait_for_selector("#modbus-read .banner")
                    check(f"{lang} points editor @{w}")
                    if lang == "en" and w == 1024:  # an edit rewrites the JSON, keeps the rest
                        row = page.locator("#form-panel .point-row").nth(3)
                        row.locator('[data-k="word_order"]').select_option("CDAB")
                        row.locator('[data-k="address"]').fill("12")
                        row.locator('[data-k="safe_value"]').fill("50")
                        row.locator('[data-k="safe_after_s"]').fill("30")
                        if row.locator('[data-field="pulse_ms"]').is_visible():
                            problems.append("points editor: a pulse offered for a register")
                        alarm = page.locator("#form-panel .point-row").nth(2)
                        alarm.locator('[data-k="dtype"]').select_option("uint16")  # no bit now
                        page.click("#form-panel [data-points-add]")
                        box = '#form-panel textarea[name="modbus_points"]'
                        pts = json.loads(page.input_value(box))
                        if "bit" in pts[2] or pts[2]["dtype"] != "uint16":
                            problems.append(f"points editor: a key that no longer fits kept: {pts[2]}")
                        want = {"name": "Ayar", "unit": 2, "fn": 3, "address": 12, "dtype": "int64",
                                "writable": True, "min": 0, "max": 100, "allowed": [0, 50, 100],
                                "word_order": "CDAB", "scale": 1, "safe_value": 50,
                                "safe_after_s": 30}
                        if pts[3] != want or len(pts) != 5 or pts[1].get("length") != 8:
                            problems.append(f"points editor: the JSON is not as edited: {pts}")
                        coil = page.locator("#form-panel .point-row").nth(4)  # the new point
                        coil.locator('[data-k="fn"]').select_option("1")
                        coil.locator('[data-k="dtype"]').select_option("bool")
                        if coil.locator('[data-field="pulse_ms"]').is_visible():
                            problems.append("points editor: a pulse offered for a read-only coil")
                        coil.locator('[data-k="writable"]').check()
                        coil.locator('[data-k="pulse_ms"]').fill("500")
                        coil.locator('[data-k="safe_value"]').fill("off")
                        coil.locator('[data-k="safe_after_s"]').fill("10")
                        new = json.loads(page.input_value(box))[4]
                        if (new.get("pulse_ms"), new.get("safe_value"),
                                new.get("safe_after_s")) != (500, False, 10):
                            problems.append(f"points editor: pulse / safe value not as typed: {new}")
                        coil.locator('[data-k="writable"]').uncheck()
                        new = json.loads(page.input_value(box))[4]
                        if {"pulse_ms", "safe_value", "safe_after_s", "writable"} & set(new):
                            problems.append(f"points editor: a read-only point kept {new}")
                        # Home Assistant's fields: there while its box is ticked, or once set
                        ha = page.locator('#form-panel [name="mqtt_ha_discovery"]')
                        cls = coil.locator('[data-field="device_class"]')
                        if cls.is_visible():
                            problems.append("points editor: a device class without discovery")
                        page.evaluate("() => document.querySelectorAll('#form-panel details')"
                                      ".forEach(d => { d.open = true; })")
                        ha.check()
                        cls.locator("input").fill(" power ")
                        ha.uncheck()
                        new = json.loads(page.input_value(box))[4]
                        if new.get("device_class") != "power" or not cls.is_visible() or \
                                coil.locator('[data-field="state_class"]').is_visible():
                            problems.append(f"points editor: Home Assistant's fields: {new}")
                        cls.locator("input").fill("")
                        if "device_class" in json.loads(page.input_value(box))[4]:
                            problems.append("points editor: an emptied device class kept")
                        page.click("#form-panel [data-points-mode]")
                        if not page.locator(box).is_visible():
                            problems.append("points editor: the JSON box is not shown again")
                        page.fill(box, '[{"name": "a",')  # invalid: stays JSON, says why
                        page.click("#form-panel [data-points-mode]")
                        note = page.locator("#form-panel [data-points-msg].banner")
                        if not (note.is_visible() and page.locator(box).is_visible()):
                            problems.append("points editor: invalid JSON gave no note")
                        print("points editor: fields rewrite the JSON, other keys kept; invalid "
                              "JSON stays in the box with a note")
                    for tab in ("ids", "transmit", "settings", "clients"):
                        can_bus(CAN_IDS[0], tab)
                        check(f"{lang} CAN bus {tab} @{w}")
                    can_bus(CAN_IDS[2], "lending")
                    check(f"{lang} CAN bus lending @{w}")
                    can_bus(CAN_IDS[1])
                    page.click("#connect summary")
                    check(f"{lang} CAN connect from your PC @{w}")
                    for path in (f"/can/{CAN_IDS[0]}/edit", "/can/new"):
                        page.goto(base + path)
                        page.wait_for_function("() => document.querySelector("
                                               "'#can-adapter-pick').options.length > 1")
                        check(f"{lang} CAN form {path.split('/')[-1]} @{w}")
                    page.goto(f"{base}/settings")
                    page.wait_for_selector("section.panel")
                    if page.evaluate("() => typeof Terminal !== 'undefined'"):
                        problems.append("xterm.js loaded on the settings page")
                    check(f"{lang} settings @{w}")
                    page.goto(f"{base}/settings?restore=config-20260101T000000Z.json#backups")
                    page.wait_for_selector("#backups h3")
                    check(f"{lang} restore preview @{w}")
                    # the change history: the versions and the differences from that backup
                    page.goto(f"{base}/changes?a=config-20260101T000000Z.json&b=live")
                    page.wait_for_selector("#changes-versions")
                    check(f"{lang} change history @{w}")
                    page.goto(f"{base}/settings/totp")   # the key and the otpauth:// link
                    page.wait_for_selector("section.panel .token-box")
                    check(f"{lang} two-factor setup @{w}")
                    preview_import(page, base, CLASSIC.format(p1=free_port(), p2=free_port()),
                                   mode="replace")
                    check(f"{lang} import preview @{w}")
                    page.goto(f"{base}/settings/audit")
                    page.wait_for_selector("form.filters")
                    check(f"{lang} audit log @{w}")
                    if w >= 1024:   # (its user filter lists the long account names)
                        filter_row(f"{lang} audit log @{w}", "form.filters", most=2)

            # Settings → SSO: the redirect URI for this browser's address, shown only when
            # the one made from the request differs (here: a proxy's X-Forwarded-Host)
            page.set_viewport_size({"width": 390, "height": 900})
            page.goto(f"{base}/settings")
            if not page.locator("#oidc-redirect-mismatch").is_hidden():
                problems.append("SSO redirect hint shown although the addresses match")
            page.set_extra_http_headers({"X-Forwarded-Host": "s2n.example.com"})
            page.goto(f"{base}/settings")
            hint = page.locator("#oidc-redirect-mismatch")
            if not hint.is_visible() or hint.locator("[data-browser-uri]").text_content() != \
                    f"{base}/auth/oidc/callback":
                problems.append("SSO redirect hint missing behind a proxy that changed the address")
            check("tr settings, SSO redirect hint @390")
            page.set_extra_http_headers({})

            # the Device field: a typed path, ↻; the ports panel's Refresh keeps "show all"
            page.set_viewport_size({"width": 1280, "height": 900})
            page.goto(f"{base}/lang/en?next=/")
            dashboard()
            open_view("Edit")
            pick = page.locator("#serial_port-pick")
            pick.locator("select").select_option(label="Other device path…")
            typed = pick.locator("[data-port-typed]")
            if not typed.is_visible() or typed.get_attribute("name") != "serial_port" \
                    or pick.locator("select").get_attribute("name") is not None:
                problems.append("Other device path: the text box did not take the field's name")
            typed.fill("/dev/ttymxc7")
            with page.expect_request(lambda r: "/api/ports/select" in r.url) as rescan:
                pick.locator("[data-port-rescan]").click()
            if "selected=%2Fdev%2Fttymxc7" not in rescan.value.url:
                problems.append(f"↻ did not send the typed path: {rescan.value.url}")
            page.wait_for_function("() => { const s = document.querySelector("
                                   "'#serial_port-pick select'); return s && s.value === "
                                   "'/dev/ttymxc7' && s.name === 'serial_port'; }")
            check("en device field after ↻ @1280")
            dashboard()
            page.evaluate("document.getElementById('ports-table')"
                          ".setAttribute('data-show-all', '1')")
            with page.expect_request(lambda r: "/api/ports/table" in r.url) as table:
                page.get_by_role("button", name="↻ Refresh").click()
            if "all=1" not in table.value.url:
                problems.append(f"Refresh dropped 'show all ports': {table.value.url}")
            print("device field: a typed path is posted as serial_port, ↻ keeps it; Refresh "
                  "keeps 'show all'")

            # the cluster panel polls every 5 s: not from a hidden tab, and at once when
            # the tab is shown again
            page.set_viewport_size({"width": 1280, "height": 900})
            dashboard()
            polls = {"/api/cluster/status": [], "/api/status": [], "/api/ports/table": []}
            set_hidden = ("h => { Object.defineProperty(document, 'hidden', {configurable: true, "
                          "get: () => h}); document.dispatchEvent(new Event('visibilitychange')); }")
            page.evaluate(set_hidden, True)
            # (counted from the tab hidden on: a refresh that went out before, while a slow
            # machine's call to hide it was on its way, is not one of a hidden tab)
            page.on("request", lambda r: [v.append(r.url) for k, v in polls.items()
                                          if r.url.split("?")[0].endswith(k)])
            page.wait_for_timeout(6500)
            for path, seen in polls.items():
                if seen:
                    problems.append(f"a hidden tab refreshed {path} {len(seen)}x")
            page.evaluate(set_hidden, False)
            page.wait_for_timeout(1500)
            for path, seen in polls.items():
                if not seen:
                    problems.append(f"showing the tab again did not refresh {path}")
            print("self-refreshing panels: no refresh while the tab is hidden, one when shown")

            page.goto(f"{base}/settings")
            page.wait_for_selector("section.panel")
            if page.locator("[data-clock-skew]").is_visible():
                problems.append("the clock note shows while the browser's and the server's agree")
            skewed = browser.new_context()
            skewed.add_cookies(page.context.cookies())
            skewed.clock.install(time=time.time() + 600)
            other = new_page(skewed)
            other.on("pageerror", lambda e: browser_errors.append(str(e)))
            for w in (1024, 390):
                other.set_viewport_size({"width": w, "height": 900})
                other.goto(f"{base}/settings")
                other.wait_for_selector("[data-clock-skew]:not([hidden])", timeout=10000)
                bad = other.evaluate(CHECK_JS)
                problems.extend(f"clock note @{w}: {b}" for b in bad)
            note = other.locator("[data-clock-skew]").inner_text()
            if "10" not in note:
                problems.append(f"the clock note doesn't say 10 minutes: {note!r}")
            print(f"settings: a browser clock 10 min ahead is noted: {note[:60]}…")
            skewed.close()
            n = len(problems)
            feedback_checks(browser, base, problems)
            print(f"dashboard feedback, focus, unsaved changes, console: "
                  f"{'OK' if len(problems) == n else f'{len(problems) - n} problem(s)'}")
            n = len(problems)
            console_checks(browser, base, problems)
            print(f"console: columns up to its scrollbar; wheel, scrollbar, keyboard and a "
                  f"finger scroll it; the hex view's heading: "
                  f"{'OK' if len(problems) == n else f'{len(problems) - n} problem(s)'}")
            n = len(problems)
            settings_checks(browser, base, problems, os.path.join(nodes[0][1], "config.json"))
            print(f"settings forms: redirect after a change, refused form refilled, reload: "
                  f"{'OK' if len(problems) == n else f'{len(problems) - n} problem(s)'}")
            n = len(problems)
            import_round_trip(browser, base, problems, os.path.join(nodes[0][1], "config.json"))
            print(f"an imported close-on string through the mapping form and back: "
                  f"{'OK' if len(problems) == n else f'{len(problems) - n} problem(s)'}")

            n = len(problems)
            can_checks(browser, base, problems, os.path.join(nodes[0][1], "config.json"))
            print(f"CAN bus page: trace live and bounded, transmit, identifiers, locks, form: "
                  f"{'OK' if len(problems) == n else f'{len(problems) - n} problem(s)'}")

            n = len(problems)
            ops_checks(browser, base, problems, os.path.join(nodes[0][1], "config.json"))
            print(f"a timed recording in the Trace panel, TLS files uploaded from the form: "
                  f"{'OK' if len(problems) == n else f'{len(problems) - n} problem(s)'}")

            # (the feedback checks' bulk restart of "short" closed its clients: the client
            # chips dashboard() waits for need them connected again)
            for c in clients:
                c.close()
            clients[:] = [socket.create_connection(("127.0.0.1", raw_a), timeout=5)
                          for _ in range(3)]

            # UDP offers raw only: picking UDP selects raw, the other protocols can't be
            # picked until the mode is TCP again
            dashboard()
            open_view("Edit")  # (in English since the Device field check)
            selects = "#form-panel select[name=network_%s]"
            protocols = ("() => { const s = document.querySelector('#form-panel "
                         "select[name=network_protocol]'); return [s.value, [...s.options]"
                         ".filter(o => o.disabled).map(o => o.value)]; }")
            page.select_option(selects % "protocol", "telnet")
            page.select_option(selects % "mode", "udp")
            if page.evaluate(protocols) != ["raw", ["telnet", "rfc2217", "modbus"]]:
                problems.append(f"UDP mode: protocol select is {page.evaluate(protocols)}")
            page.select_option(selects % "mode", "server")
            if page.evaluate(protocols) != ["raw", []]:
                problems.append(f"server mode: protocol select is {page.evaluate(protocols)}")
            print("mapping form: UDP leaves only raw to pick, TCP all protocols")

            # the content rules' rows: Add a rule / Remove number the rows' fields and the
            # count the save reads; the pattern's example follows the match type
            rows = ("() => { const b = document.querySelector('#form-panel "
                    "#mf-alarms [data-content-rules]'); return [b.querySelector('[data-cr-count]').value, "
                    "[...b.querySelectorAll('[data-cr-rows] [data-cr]')].map(f => f.name), "
                    "b.querySelector('[data-cr-add]').disabled]; }")
            before = page.evaluate(rows)
            n_rows = int(before[0])
            page.click("#mf-alarms [data-cr-add]")
            count, names, _full = page.evaluate(rows)
            new = [x for x in names if x.startswith(f"opt_cr{n_rows}_")]
            if count != str(n_rows + 1) or len(new) != 7:
                problems.append(f"content rules: Add a rule gave {count} rows, {names}")
            last = "#mf-alarms [data-cr-rows] [data-cr-row]:last-child "
            page.select_option(last + "[data-cr=match]", "hex")
            if page.get_attribute(last + "[data-cr=pattern]", "placeholder") != "e.g. 02 FF 10":
                problems.append("content rules: the pattern's example did not follow the type")
            if page.evaluate(f"() => document.querySelector('{last}[data-cr=pattern]')"
                             ".required") is not True:
                problems.append("content rules: an added row's pattern is not required")
            page.click("#mf-alarms [data-cr-rows] [data-cr-row]:first-child [data-cr-remove]")
            count, names, _full = page.evaluate(rows)
            want = [f"opt_cr{i}_{k}" for i in range(n_rows)
                    for k in ("name", "match", "enabled", "pattern", "direction", "interval_s",
                              "reason")]
            if count != str(n_rows) or names != want:
                problems.append(f"content rules: after Remove {count} rows, {names}")
            page.evaluate("() => document.querySelector('#form-panel form')"
                          ".removeAttribute('data-dirty')")
            print("mapping form: content rules added and removed, their fields numbered")

            # the form data the browser posts for each kitchen-sink mapping is what
            # tests/_formsubmit.py computes from the same page, and saving the form
            # unchanged keeps every setting — on this node and on the peer
            page.goto(f"{base}/lang/en?next=/")
            dashboard()
            token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")
            form_data = "() => [...new FormData(document.querySelector('#form-panel form'))]"
            for where, tmp, url_of, node, node_key in (
                    ("this node", nodes[0][1], lambda mid: f"/api/mappings/{mid}/form", base,
                     ""),
                    ("the peer", nodes[1][1], lambda mid: "/api/cluster/peer-form?" +
                     urllib.parse.urlencode({"host": "127.0.0.1", "port": ui_b, "mid": mid}),
                     f"http://127.0.0.1:{ui_b}", key)):
                cfg_path = os.path.join(tmp, "config.json")
                before = running(page, node, cfg_path, node_key)["mappings"]
                last_save = "none yet"
                for sink in form_cases.mappings():
                    url = url_of(sink["id"])
                    answer = page.request.get(base + url, headers={"X-CSRF-Token": token})
                    sent = answer.text()
                    page.evaluate("u => htmx.ajax('GET', u, {target: '#form-panel', "
                                  "swap: 'innerHTML'})", url)
                    try:
                        page.wait_for_selector(
                            f"#form-panel input[name=name][value='{sink['name']}']")
                    except Exception:   # (what came instead: for the failure's message)
                        panel = page.evaluate(
                            "() => { const p = document.querySelector('#form-panel'); "
                            "if (!p) return 'no #form-panel'; const n = p.querySelector("
                            "'input[name=name]'); return [n ? n.outerHTML : 'no name input', "
                            "getComputedStyle(p).display, p.innerHTML.slice(0, 1500)]; }")
                        tails = []
                        for _proc, node_tmp, _log in nodes:
                            try:
                                with open(os.path.join(node_tmp, "server.log"), "rb") as fh:
                                    tails.append(fh.read()[-5000:].decode("utf-8", "replace"))
                            except OSError as e:
                                tails.append(str(e))
                        raise AssertionError(
                            f"{sink['name']} on {where}: the form did not show; GET {url} -> "
                            f"{answer.status}, {sent[:400]!r}; #form-panel: {panel!r}; the save "
                            f"before: {last_save}\n--- this node's log (end):\n{tails[0]}\n"
                            f"--- the peer's log (end):\n{tails[1]}") from None
                    page.wait_for_timeout(200)
                    real = [tuple(x) for x in page.evaluate(form_data)]
                    if real != browser_post(sent):
                        problems.append(f"{sink['name']} on {where}: the browser posts {real}, "
                                        f"tests/_formsubmit.py says {browser_post(sent)}")
                    refused = page.evaluate(
                        "() => [...document.querySelectorAll('#form-panel form :invalid')]"
                        ".filter(e => e.name).map(e => e.name)")
                    if refused:  # htmx would not submit it
                        problems.append(f"{sink['name']} on {where}: the browser refuses "
                                        f"{refused}")
                        continue
                    t_save = time.monotonic()
                    with page.expect_response(lambda r: r.request.method == "POST"
                                              and "save" in r.url) as saved:
                        page.click("#form-panel button[type=submit]")
                    banner = page.evaluate(
                        "() => (document.querySelector('#form-panel .banner.error') || {})"
                        ".textContent || ''")
                    last_save = (f"{sink['name']}: {saved.value.status} after "
                                 f"{time.monotonic() - t_save:.1f} s, banner {banner!r}")
                    if banner and node_key:   # (the peer did not answer: what it does)
                        last_save += f"; the peer: {threads_of(nodes[1][0].pid)}"
                        last_save += f"; its stacks: {stacks_of(nodes[1][0], nodes[1][1])}"
                    if saved.value.status != 200:
                        problems.append(f"{sink['name']} on {where}: saving it unchanged "
                                        f"answered {saved.value.status}")
                after = running(page, node, cfg_path, node_key)["mappings"]
                problems.extend(f"{a['name']} on {where} changed by an unchanged save: {a} -> {b}"
                                for a, b in zip(before, after, strict=True) if a != b)
            print("mapping form: the browser posts what tests/_formsubmit.py computes; an "
                  "unchanged save keeps every setting, on this node and on the peer")
            _check_website_landing(browser, problems, browser_errors)
            browser.close()

        assert not problems, "layout problems:\n  " + "\n  ".join(problems)
        assert not browser_errors, "browser errors:\n  " + "\n  ".join(browser_errors)
        print("\nPASS: long names, paths and errors stay inside their panels at "
              f"{', '.join(map(str, WIDTHS))} px, in English and Turkish")
    finally:
        for c in clients:
            c.close()
        failed = sys.exc_info()[0] is not None
        for proc, tmp, log in nodes:
            if failed:   # a server error's traceback, for the failure's message
                _print_tracebacks(os.path.join(tmp, "server.log"))
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
            shutil.rmtree(tmp, ignore_errors=True)


def _print_tracebacks(path: str, most: int = 3) -> None:
    """The last tracebacks a node's log holds (a request answered 500), each with the
    line before it."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    starts = [i for i, ln in enumerate(lines) if ln.startswith("Traceback")][-most:]
    for i in starts:
        end = next((j for j in range(i + 1, len(lines)) if lines[j] and not lines[j][0].isspace()
                    and not lines[j].startswith("Traceback")), len(lines) - 1)
        print("\n".join(lines[max(0, i - 1):end + 1]), file=sys.stderr)


def _check_website_landing(browser, problems: list[str], browser_errors: list[str]) -> None:
    """Build the static project landing page (EN + TR) and verify zero overflow, decoded
    gallery screenshots, strict CSP, and <dialog id="lightbox"> open/close in Chromium."""
    import functools
    import http.server
    import socketserver
    import threading

    tools_build = os.path.join(ROOT, "tools", "build")
    if tools_build not in sys.path:
        sys.path.insert(0, tools_build)
    import build_site

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    class _ReuseServer(socketserver.TCPServer):
        allow_reuse_address = True

    with tempfile.TemporaryDirectory(prefix="s2n-site-ui-") as site_tmp:
        site_out = os.path.join(site_tmp, "web")
        build_site.build(site_out, build_site.default_version(), docs=False)
        handler = functools.partial(_QuietHandler, directory=site_out)
        srv = _ReuseServer(("127.0.0.1", 0), handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            for lang, path in (("en", "/"), ("tr", "/tr/")):
                for label, vp in (("1280", {"width": 1280, "height": 900}),
                                  ("320", {"width": 320, "height": 640})):
                    pg = new_page(browser, viewport=vp)
                    pg.on("pageerror",
                          lambda e, lg=lang, lb=label: browser_errors.append(
                              f"website {lg}@{lb}: {e}"))
                    pg.on("console",
                          lambda m, lg=lang, lb=label: browser_errors.append(
                              f"website {lg}@{lb}: {m.text}") if m.type == "error" else None)
                    try:
                        pg.goto(f"http://127.0.0.1:{port}{path}", wait_until="networkidle")
                        pg.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        pg.wait_for_timeout(150)
                        overflow = pg.evaluate(
                            "document.documentElement.scrollWidth > "
                            "document.documentElement.clientWidth")
                        if overflow:
                            problems.append(f"website {lang} @{label}: horizontal overflow")
                        broken = pg.evaluate(
                            "() => [...document.querySelectorAll('img')]"
                            ".filter(i => !i.complete || i.naturalWidth === 0)"
                            ".map(i => i.getAttribute('src'))")
                        if broken:
                            problems.append(f"website {lang} @{label}: broken images {broken}")
                        if label == "1280":
                            pg.locator(".gallery-link").first.click()
                            pg.wait_for_timeout(150)
                            is_open = pg.evaluate("document.getElementById('lightbox').open")
                            img_ok = pg.evaluate(
                                "() => { const i = document.querySelector('#lightbox-media img');"
                                " return Boolean(i && i.complete && i.naturalWidth > 0); }")
                            if not is_open or not img_ok:
                                problems.append(
                                    f"website {lang}: lightbox failed to open/load image")
                            pg.locator("#lightbox-close").click()
                            if pg.evaluate("document.getElementById('lightbox').open"):
                                problems.append(f"website {lang}: lightbox did not close")
                    finally:
                        pg.close()
            print("website landing (EN + TR, 1280 & 320 px, gallery images & lightbox): OK")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    main()
