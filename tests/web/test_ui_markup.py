"""The markup the long-text layout fix relies on (issue #26) — no browser needed.

tests/web/test_ui_layout.py measures the real layout in Chromium (opt-in); this
portable test guards the template side of the contract on every platform:

  * the `softbreak` filter escapes first and only then adds <wbr> after
    / \\ _ . : @ -  (its output is marked safe, so this is the XSS guard);
  * the mappings / cluster / ports tables sit in a .table-scroll wrapper and are
    .stackable; every row button is inside td.col-actions > div.row-actions;
    every data cell (not the name, not the buttons) has a data-label for the
    phone card layout; each row spans exactly as many columns as the header;
  * a mapping name / device path full of HTML is rendered escaped;
  * the static assets carry ?v=<a hash of the static files> (fresh CSS/JS as soon as
    one changes), and only the dashboard (where the console opens) loads xterm.js;
  * htmx runs with eval, fragment <script>s and its injected <style> off, and settles
    swapped-in content at once (#292);
  * every password field says what it is (autocomplete), and the fields of a third-party
    secret (MQTT, LDAP, OIDC, SMTP, webhook, cluster key) are not taken for a sign-in
    form: new-password, the password managers' opt-outs, their user name fields off;
  * the mapping form does not offer a Modbus gateway the options it doesn't use;
  * the CAN pages: the buses' table and the clients tab keep the tables' contract, with
    each role's buttons; the bus header names locks, a stuck transmit path and settings
    that differ; the bus page's tabs are an ARIA tablist by role; its scripts' texts are on
    the page; the bus form is sent by can.js with a required listen-only / take-part
    choice; the CAN scripts put no server HTML into the page;
  * the bootloader environment (3.8.0): Settings → Bootloader profiles only for operators
    and admins, the profile editor without the board's settings, the console pane's
    snapshots, comparisons and jobs — static/bootenv.js run on a DOM stand-in with node.

Run: python3 tests/web/test_ui_markup.py
"""
import glob
import html
import html.parser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, ROOT)

from markupsafe import Markup

from ser2netweb import __version__
from ser2netweb.config import MappingConfig
from ser2netweb.web.server import asset_version, make_templates, softbreak

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "source", "track", "wbr"}
EVIL = '<img src=x onerror="alert(1)">_x'
BY_ID = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0"


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    def classes(self):
        return set((self.attrs.get("class") or "").split())

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def ancestors(self):
        n = self.parent
        while n is not None:
            yield n
            n = n.parent


def parse(markup):
    """Tiny DOM: enough to check nesting (html.parser is stdlib)."""
    root = Node("#root", {}, None)

    class P(html.parser.HTMLParser):
        cur = root

        def handle_starttag(self, tag, attrs):
            node = Node(tag, attrs, self.cur)
            self.cur.children.append(node)
            if tag not in VOID:
                self.cur = node

        def handle_endtag(self, tag):
            n = self.cur
            while n is not root and n.tag != tag:
                n = n.parent
            if n is not root:
                self.cur = n.parent

    P().feed(markup)
    return root


def check_table_contract(markup, where):
    root = parse(markup)
    tables = [n for n in root.walk() if n.tag == "table"]
    assert tables, f"{where}: no table rendered"
    for t in tables:
        assert "stackable" in t.classes(), f"{where}: table is not .stackable"
        assert any("table-scroll" in a.classes() for a in t.ancestors()), \
            f"{where}: table is not inside a .table-scroll wrapper"
        ncols = sum(1 for n in t.walk() if n.tag == "th")
        for tr in (n for n in t.walk() if n.tag == "tr"):
            cells = [c for c in tr.children if c.tag in ("td", "th")]
            span = sum(int(c.attrs.get("colspan") or 1) for c in cells)
            assert span == ncols, f"{where}: a row spans {span} columns, the header has {ncols}"
            if len(cells) > 1 and cells[0].tag == "td":
                for c in cells:
                    if not (c.classes() & {"col-name", "col-actions"}):
                        assert c.attrs.get("data-label"), \
                            f"{where}: data cell without data-label (phone cards need it)"
    for b in (n for n in root.walk() if n.tag == "button"):
        anc = list(b.ancestors())
        if any(a.attrs.get("id") == "summary" for a in anc):
            continue   # (3.10.0: the summary strip, swapped above the panel out of band)
        assert any("row-actions" in a.classes() for a in anc), f"{where}: button outside .row-actions"
        assert any(a.tag == "td" and "col-actions" in a.classes() for a in anc), \
            f"{where}: button outside td.col-actions"
    # (3.10.0, 3.11.0) a row's More menu: its button names its list, the list names it back;
    # every item (a button, or a link to a page) is in a list of its row, out of the Tab order
    by_id = {n.attrs["id"]: n for n in root.walk() if n.attrs.get("id")}
    for t in (n for n in root.walk() if "data-menu-toggle" in n.attrs):
        menu = by_id.get(t.attrs.get("aria-controls"))
        assert menu is not None and menu.attrs.get("role") == "menu" and "hidden" in menu.attrs \
            and menu.attrs.get("aria-labelledby") == t.attrs.get("id"), f"{where}: More {t.attrs}"
        assert t.attrs.get("aria-haspopup") == "menu" and t.attrs.get("aria-expanded") == "false", \
            f"{where}: More {t.attrs}"
    for item in (n for n in root.walk() if n.attrs.get("role") == "menuitem"):
        anc = list(item.ancestors())
        assert item.tag in ("button", "a") and "menu-item" in item.classes() and \
            item.attrs.get("tabindex") == "-1" and item.attrs.get("id"), f"{where}: item {item.attrs}"
        assert any(a.attrs.get("role") == "menu" for a in anc) and \
            any("row-actions" in a.classes() for a in anc), f"{where}: item outside a row's menu"
    return root


def row_actions(markup):
    """(3.11.0) Each row's actions by the end of their ids (after the row's prefix, the id of
    its name without "name"): (those on the row, "more" for its More menu; the menu's items,
    "-" for a separator), for the rows that have actions."""
    rows = []
    for tr in (n for n in parse(markup).walk() if n.tag == "tr"):
        acts = next((n for n in tr.walk() if "row-actions" in n.classes()), None)
        name = next((n.attrs["id"] for n in tr.walk() if n.attrs.get("id", "").endswith("-name")), "")
        if acts is None or not name:
            continue
        cut = len(name) - len("name")
        kids = [k for c in acts.children for k in (c.children if "btn-group" in c.classes() else [c])]
        shown = ["more" if "menu" in c.classes() else c.attrs.get("id", "")[cut:]
                 for c in kids if c.tag in ("button", "a") or "menu" in c.classes()]
        menu = next((n for n in acts.walk() if n.attrs.get("role") == "menu"), None)
        items = ["-" if c.attrs.get("role") == "separator" else c.attrs.get("id", "")[cut:]
                 for c in (menu.children if menu else [])]
        rows.append((shown, items))
    return rows


def test_softbreak():
    out = softbreak(BY_ID)
    assert isinstance(out, Markup)
    assert str(out).replace("<wbr>", "") == BY_ID, "softbreak must not change the text"
    assert "by-<wbr>id/<wbr>usb-<wbr>FTDI_<wbr>FT232R_" in out
    evil = str(softbreak(EVIL))
    assert "<img" not in evil and "&lt;img" in evil and "&#34;alert(1)&#34;" in evil, evil
    assert "&<wbr>" not in evil and ";<wbr>" not in str(softbreak("a&b;c")), "entity split"
    assert str(softbreak(r"C:\COM3")) == r"C:<wbr>\<wbr>COM3"
    assert str(softbreak("plain")) == "plain"
    print("softbreak: escapes first, then <wbr> after separators only  OK")


def mappings():
    long_name = "PRODUCTION_LINE_3_PLC_SIEMENS_S7_1500_MAIN_CONTROLLER_BUILDING_B"
    return [
        MappingConfig.from_dict({"id": "m1", "name": long_name, "enabled": True,
                                 "serial": {"port": BY_ID},
                                 "network": {"mode": "server", "port": 4001, "max_connections": 4}}),
        MappingConfig.from_dict({"id": "m2", "name": EVIL, "enabled": False,
                                 "serial": {"port": EVIL},
                                 "network": {"mode": "client", "remote_host": "host.example",
                                             "remote_port": 4001}}),
        MappingConfig.from_dict({"id": "m3", "name": "bridge", "kind": "serialbridge",
                                 "serial": {"port": BY_ID}, "serial_b": {"port": BY_ID + "-b"}}),
    ]


def test_mappings_table():
    tpl = make_templates().env.get_template("_mappings_body.html")
    statuses = {"m1": {"state": "reconnecting", "last_error": f"could not open port {BY_ID}",
                       "client_count": 2, "dropped_clients": 1, "bytes_in": 10, "bytes_out": 20,
                       "bytes_dropped": 7,
                       "clients": [{"peer": "127.0.0.1:50000", "duration": "3m", "priority": True}]}}
    for can_edit in (True, False):
        out = tpl.render(mappings=mappings(), statuses=statuses, can_edit=can_edit)
        root = check_table_contract(out, f"mappings table (can_edit={can_edit})")
        assert "<img" not in out and "&lt;img" in out, "mapping name/path must be escaped"
        # (3.10.0) a device path is a chip: one unbroken line, cut at its start where it
        # doesn't fit, the whole path in its title
        assert f'<span class="path" title="{BY_ID}"><bdi>{BY_ID}</bdi></span>' in out, \
            out[out.find('class="path"') - 20:][:200]
        table = next(n for n in root.walk() if n.tag == "table")
        n_btn = sum(1 for n in table.walk() if n.tag == "button")
        # (3.8.0: Console and History for every mapping and every role - the log and the
        # trace files are tabs of History -; 3.10.0: for operators the state action (Stop or
        # Start) and More, whose menu has Restart (m2 is disabled: none), Edit, Copy, Delete)
        assert n_btn == (8 + 7 + 8 if can_edit else 2 * 3), f"unexpected button count {n_btn}"
        for mid, run in (("m1", ["restart"]), ("m2", []), ("m3", ["restart"])):
            ids = [n.attrs["id"][len(f"m-{mid}-"):] for n in root.walk()
                   if n.tag == "button" and n.attrs.get("id", "").startswith(f"m-{mid}-")]
            want = ["run", "console", "history", "more", *run, "edit", "copy", "delete"] \
                if can_edit else ["console", "history"]
            assert ids == want, (can_edit, mid, ids)
        assert ">Console</button>" in out and ">Monitor<" not in out and ">Trace<" not in out
        assert "/log\"" not in out and "/traces\"" not in out, "Log and Trace are History's tabs"
        err = next(n for n in root.walk() if "err-small" in n.classes())
        assert err.attrs.get("title", "").endswith(BY_ID), "full error belongs in the tooltip"
        # the counters say what they count; dropped data is flagged in the same cell
        th = [n for n in root.walk() if n.tag == "th"][5]
        assert th.attrs.get("title", "").startswith("In: bytes read from the serial device"), th.attrs
        cell = next(n for n in root.walk() if n.attrs.get("data-label") == "In / Out")
        warn = [n for n in cell.walk() if "err-small" in n.classes()]
        assert len(warn) == 1 and "not written to the serial device" in warn[0].attrs["title"], warn
        assert out.count("7 bytes dropped") == 1, "only the mapping that dropped data is flagged"
    # (3.8.0) a mapping with a bootloader (api_status gives `boot` to operators and admins
    # only: the rows of GET /api/bootenv/rows that aren't type none): its type, its status,
    # an unsaved-changes mark, a Bootloader button after History
    boot = {"m1": {"type": "uboot", "status": "differs", "dirty": True},
            "m2": {"type": "custom", "status": "no_default", "dirty": False},
            "m3": {"type": "uboot", "status": "", "dirty": False}}
    out = tpl.render(mappings=mappings(), statuses=statuses, can_edit=True, boot=boot)
    root = check_table_contract(out, "mappings table with bootloaders")
    for mid, run in (("m1", ["restart"]), ("m2", []), ("m3", ["restart"])):
        ids = [n.attrs["id"][len(f"m-{mid}-"):] for n in root.walk()
               if n.tag == "button" and n.attrs.get("id", "").startswith(f"m-{mid}-")]
        assert ids == ["run", "console", "history", "more", *run, "bootloader", "edit", "copy",
                       "delete"], ids
    line = {n.attrs["id"]: n for n in root.walk() if "be-row" in n.classes()}
    assert sorted(line) == ["m-m1-boot", "m-m2-boot", "m-m3-boot"], sorted(line)
    tags = {k: [t.attrs.get("class") for t in v.walk() if t.tag == "span"]
            for k, v in line.items()}
    assert tags == {"m-m1-boot": ["tag", "tag tag-warn", "tag tag-warn"],
                    "m-m2-boot": ["tag", "tag"], "m-m3-boot": ["tag"]}, tags
    assert ">U-Boot</span>" in out and ">other</span>" in out and ">differs from default<" in out
    assert "bootloader=1" in out and out.count('data-be-status="') == 2, out.count("data-be-status")
    assert all(n.attrs.get("title") for v in line.values() for n in v.walk() if n.tag == "span")
    empty = tpl.render(mappings=[], statuses={}, can_edit=True)
    check_table_contract(empty, "empty mappings table")
    print("mappings table: wrapper, card labels, buttons in their cell, escaping; a mapping's "
          "bootloader (type, status, Bootloader button)  OK")


def test_durations_translated():
    """Connection times and a node's uptime are written with the page's units (the REST
    API's duration stays as the engine writes it); a client without connected_at (an
    older peer's payload) shows the duration it came with."""
    import time

    from ser2netweb import i18n
    from ser2netweb.web.routes.cluster import _fmt_uptime
    tpl = make_templates().env.get_template("_mappings_body.html")
    clients = [{"peer": "10.0.0.5:5000", "duration": "1h 02m", "connected_at": time.time() - 3725},
               {"peer": "10.0.0.6:5000", "duration": "7m 01s"}]
    statuses = {"m1": {"state": "running", "client_count": 2, "clients": clients}}
    tok = i18n.set_language("tr")
    try:
        out = tpl.render(mappings=mappings(), statuses=statuses, can_edit=False)
        uptime = (_fmt_uptime(90000), _fmt_uptime(3725), _fmt_uptime(59))
    finally:
        i18n.reset(tok)
    assert '<span class="dur">1 sa 02 dk</span>' in out and "1h 02m" not in out, out[out.find("peer mono"):][:300]
    assert '<span class="dur">7m 01s</span>' in out, "without connected_at: the text it came with"
    assert uptime == ("1 gün 1 sa", "1 sa 2 dk", "0 dk"), uptime
    assert _fmt_uptime(90000) == "1d 1h", "English outside a Turkish request"
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    assert 'tr("dur_hm", "{0}h {1}m"' in js and '"h "' not in js, "app.js counts on with the same units"
    print("durations: connection times and uptime in the page's units, older payloads as sent  OK")


def test_cluster_table():
    tpl = make_templates().env.get_template("_cluster_body.html")
    node_maps = [{"id": "x1", "name": EVIL, "enabled": True, "kind": "server/raw",
                  "endpoint": "127.0.0.1:4001", "serial": BY_ID, "state": "running",
                  "client_count": 1, "bytes_in": 1, "bytes_out": 2},
                 {"id": "x2", "name": "off", "enabled": False, "kind": "client/raw",
                  "endpoint": "→ h:1", "serial": "COM3", "state": "stopped",
                  "client_count": 0, "bytes_in": 0, "bytes_out": 0}]
    nodes = [
        {"name": "this-host", "self": True, "source": "self", "ip": "10.0.0.1", "port": 8080,
         "addr": "10.0.0.1:8080", "scheme": "http", "online": True, "uptime": "1h",
         "version": __version__, "running_count": 1, "mapping_count": 2, "mappings": node_maps},
        {"name": "peer-host", "self": False, "source": "manual", "ip": "fd00::2", "port": 8443,
         "addr": "[fd00::2]:8443", "url": "https://[fd00::2]:8443/", "reported": EVIL,
         "scheme": "https", "online": True, "uptime": "2h", "version": __version__,
         "running_count": 1, "mapping_count": 2, "mappings": node_maps,
         "caps": frozenset({"control", "edit"})},
        {"name": "gone", "self": False, "source": "auto", "ip": "10.0.0.3", "port": 8080,
         "addr": "10.0.0.3:8080", "url": "http://10.0.0.3:8080/", "scheme": "http",
         "online": False, "mappings": []},
    ]
    out = tpl.render(nodes=nodes, can_edit=True, peers_hidden=False, discovery_error="")
    root = check_table_contract(out, "cluster table")
    assert "<img" not in out and "&lt;img" in out, "peer names and addresses must be escaped"
    buttons = [n for n in root.walk() if n.tag == "button"]
    # (3.11.0) Stop, More: Restart, Edit / Start, More: Edit
    assert len(buttons) == 4 + 3, "only the peer's rows get buttons (Stop+More+Restart+Edit / Start+More+Edit)"
    # the actions name the peer by its host + port only (the server finds its scheme)
    vals = [json.loads(b.attrs["hx-vals"]) for b in buttons if "hx-vals" in b.attrs]
    assert vals and all(v["host"] == "fd00::2" and v["port"] == 8443 and "scheme" not in v
                        for v in vals), vals
    edit = next(b.attrs["hx-get"] for b in buttons if "hx-get" in b.attrs)
    assert edit.startswith("/api/cluster/peer-form?host=fd00%3A%3A2&port=8443&mid="), edit
    opens = [n.attrs["href"] for n in root.walk() if n.tag == "a"]
    assert opens == ["https://[fd00::2]:8443/"], "Open only for an online peer, at its URL"
    check_table_contract(tpl.render(nodes=[], can_edit=True), "empty cluster table")
    print("cluster table: wrapper, card labels, buttons in their cell, escaping  OK")

    # (3.11.0) a peer's row as a dashboard row: Stop / Start and History on the row, the rest
    # in its More menu (the live change's buttons after a separator); a viewer, a peer that
    # can't be managed from here (no "control"): History only; this node's rows: none
    live = dict(nodes[1], id="0123456789abcdef", caps=frozenset({"control", "edit", "live-settings"}),
                mappings=[dict(node_maps[0], live_change="changed"), node_maps[1]],
                live={"count": 2, "removed": [{"id": "x3", "name": "gone"}]})
    for can_edit, caps, want in (
            (True, live["caps"], [(["run", "history", "more"], ["restart", "edit", "-", "save-default", "revert"]),
                                  (["run", "history", "more"], ["edit"]),
                                  (["save-default", "revert"], [])]),
            (True, frozenset({"control"}), [(["run", "history", "more"], ["restart"]),
                                            (["run", "history"], [])]),
            (True, frozenset(), [(["history"], []), (["history"], [])]),
            (False, live["caps"], [(["history"], []), (["history"], [])])):
        out = tpl.render(nodes=[nodes[0], dict(live, caps=caps)], can_edit=can_edit)
        check_table_contract(out, f"cluster table ({can_edit}, {sorted(caps)})")
        got = row_actions(out)
        assert got == want, (can_edit, sorted(caps), got)
    viewer = tpl.render(nodes=[nodes[0], live], can_edit=False)
    assert "data-menu" not in viewer and "-run\"" not in viewer, "a viewer: History only"
    print("cluster table: a peer's row is its state action, History and More (Restart, Edit, "
          "its live change's buttons); History only for a viewer or a peer without control  OK")

    # what a peer can do decides its buttons: 2.5.x (no version) is only shown, 2.6.0
    # has no remote edit; another version is tagged, and a mixed cluster gets a banner
    from ser2netweb.web.routes.cluster import peer_caps
    # (3.11.0: the state action on the row, the others in its More menu: "More", then them)
    for payload, caps, labels in (
            ({"version": __version__, "caps": ["control", "edit"]}, {"control", "edit"},
             ["Stop", "More", "Restart", "Edit", "Start", "More", "Edit"]),
            ({}, set(), []), ({"version": "2.5.0"}, set(), []),
            ({"version": "2.6.0"}, {"control"}, ["Stop", "More", "Restart", "Start"]),
            ({"version": "2.6.1"}, {"control", "edit"},
             ["Stop", "More", "Restart", "Edit", "Start", "More", "Edit"]),
            ({"version": "3.0.0", "caps": ["control"]}, {"control"}, ["Stop", "More", "Restart", "Start"])):
        assert peer_caps(payload) == caps, (payload, peer_caps(payload))
        peer = dict(nodes[1], caps=peer_caps(payload), version=payload.get("version", ""),
                    age="older" if payload.get("version", "x") < __version__ else "")
        out = tpl.render(nodes=[nodes[0], peer], can_edit=True,
                         notes={"versions": ["2.6.0", __version__]})
        got = re.findall(r'<button [^>]*class="(?:btn sm|btn sm quiet menu-toggle|menu-item)"[^>]*>([^<]*)<', out)
        assert got == labels, (payload, got)
        assert ("view only" in out) == (not caps) and ("no remote edit" in out) == (
            caps == {"control"}), (payload, out[:2000])
        assert ("older version" in out) == (peer["age"] == "older"), payload
        assert "run different versions (2.6.0, " in out
    print("cluster table: actions follow what the peer can do (caps, else its version); "
          "other versions tagged, a mixed cluster pointed out  OK")


def test_counters_and_empty_state():
    """In / Out in B / KB / MB / GB in both tables (the exact counts stay in the REST API
    and /metrics); a dashboard without mappings tells viewers nothing about an "Add
    mapping" button they don't have."""
    from ser2netweb.web.routes.common import bytesize
    assert [bytesize(n) for n in (0, 1023, 1024, 1536, 10 * 1048576 + 1, 5 << 30, 3 << 40)] == \
        ["0 B", "1023 B", "1.0 KB", "1.5 KB", "10.0 MB", "5.0 GB", "3.0 TB"]
    assert bytesize("junk") == "junk" and bytesize(None) == "None", "a peer's odd value as is"
    env = make_templates().env
    rows = env.get_template("_mappings_body.html").render(
        mappings=mappings(), can_edit=True,
        statuses={"m1": {"state": "running", "bytes_in": 2048, "bytes_out": 5 * 1048576}})
    assert '<span id="m-m1-bytes">2.0 KB / 5.0 MB</span>' in rows, rows
    nodes = [{"name": "n", "self": True, "source": "self", "ip": "10.0.0.1", "port": 8080,
              "addr": "10.0.0.1:8080", "online": True,
              "mappings": [{"id": "x1", "name": "a", "enabled": True, "bytes_in": 512,
                            "bytes_out": 3 << 30, "state": "running"}]}]
    cluster = env.get_template("_cluster_body.html").render(can_edit=True, nodes=nodes)
    assert '<span id="c-10_0_0_1_8080-x1-bytes">512 B / 3.0 GB</span>' in cluster, cluster
    tpl = env.get_template("_mappings_body.html")
    assert "Click “Add mapping”" in tpl.render(mappings=[], statuses={}, can_edit=True)
    viewer = tpl.render(mappings=[], statuses={}, can_edit=False)
    assert "No mappings yet." in viewer and "Add mapping" not in viewer, viewer
    print("counters in B/KB/MB/GB (both tables); viewers' empty table without the Add hint  OK")


def test_ports_table_and_assets():
    env = make_templates().env
    ports = [{"device": BY_ID, "description": "FT232R USB UART", "vid": "0403", "pid": "6001",
              "serial_number": "A50285BI", "manufacturer": "FTDI"}]
    out = env.get_template("_ports_table.html").render(ports=ports, in_use={BY_ID})
    check_table_contract(out, "ports table")

    class Req:
        class state:
            csrf_token = "t"
            user = None
    page = env.get_template("base.html").render(request=Req)
    version = asset_version()
    assert len(version) == 12 and version != __version__, version
    for asset in ("app.css", "app.js", "points.js", "theme.js", "htmx.min.js"):
        assert f"/static/{asset}?v={version}" in page, f"{asset} lacks the ?v= cache-buster"
    assert "xterm" not in page, "xterm.js loads on the dashboard only"
    tpl = env.get_template("dashboard.html")
    head = "".join(tpl.blocks["head"](tpl.new_context({"request": Req})))
    for asset in ("xterm.js", "xterm.css", "xterm-addon-fit.js"):
        assert f"/static/{asset}?v={version}" in head, f"the dashboard lacks {asset}"
    with open(os.path.join(ROOT, "ser2netweb", "web", "templates", "base.html"), encoding="utf-8") as fh:
        base = fh.read()
    assert base.index("{% block head %}") < base.index('/static/app.css'), \
        "app.css comes after a page's own CSS"
    print("ports table contract + versioned static asset URLs, xterm on the dashboard only  OK")


def test_htmx_config():
    """htmx runs without the features the UI doesn't use: eval (hx-on, js: values, trigger
    filters), <script> elements from fragments, the indicator <style> it would inject; and
    settles swapped-in content at once: it wires their buttons when it settles, and a click
    on a row a refresh had just brought did nothing for its default 20 ms (#292; the click
    itself: tests/web/test_ui_controls.py). The meta is read when htmx starts, so it must
    come before the htmx script."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    nodes = list(parse(make_templates().env.get_template("base.html").render(request=Req)).walk())
    meta = [i for i, n in enumerate(nodes) if n.tag == "meta"
            and n.attrs.get("name") == "htmx-config"]
    script = [i for i, n in enumerate(nodes) if n.tag == "script"
              and "/static/htmx.min.js" in (n.attrs.get("src") or "")]
    assert len(meta) == 1 and len(script) == 1 and meta[0] < script[0], (meta, script)
    config = json.loads(nodes[meta[0]].attrs["content"])
    assert config == {"allowEval": False, "allowScriptTags": False,
                      "includeIndicatorStyles": False, "defaultSettleDelay": 0}, config
    print("htmx: no eval, no <script> from fragments, no injected <style>, settles at once  OK")


# third-party secrets and the user name / id beside each: never this UI's sign-in
SECRET_FIELDS = {"mqtt_password", "ldap_bind_password", "oidc_client_secret", "key",
                 "notify_smtp_password", "notify_webhook_url", "tls_key_password",
                 "notify_m365_client_secret",
                 "network_tls_key_password"}
SECRET_IDS = {"mqtt_username", "ldap_bind_dn", "oidc_client_id", "notify_smtp_username",
              "notify_m365_client_id"}
PM_OPT_OUT = ("data-1p-ignore", "data-lpignore", "data-bwignore")


def test_secret_fields():
    """A browser or password manager fills the saved ser2netweb sign-in into an empty password
    field that looks like the half of a login form; saved there, the admin password would
    end up in config.json as the MQTT, LDAP, OIDC or SMTP password, the cluster key or a TLS
    key password (an unencrypted key never needs one, so nothing would refuse it)."""
    inputs = []
    for f in sorted(glob.glob(os.path.join(ROOT, "ser2netweb", "web", "templates", "*.html"))):
        src = open(f, encoding="utf-8").read()
        inputs += [(os.path.basename(f), n) for n in parse(src).walk() if n.tag == "input"]
    for where, n in inputs:
        if n.attrs.get("type") == "password":
            assert n.attrs.get("autocomplete") in ("current-password", "new-password"), \
                (where, n.attrs.get("name"), n.attrs.get("autocomplete"))
    names = {n.attrs.get("name"): n for _w, n in inputs if n.attrs.get("type") != "hidden"}
    for name in SECRET_FIELDS:
        n = names[name]
        assert all(a in n.attrs for a in PM_OPT_OUT), (name, n.attrs)
        if name == "notify_webhook_url":   # never shown back; a URL, not a password
            assert n.attrs["type"] == "url" and n.attrs.get("autocomplete") == "off", n.attrs
            assert n.attrs.get("spellcheck") == "false", n.attrs
            css = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.css"), encoding="utf-8").read()
            assert "input[type=url]" in css, "a URL field is styled like the text fields"
        else:
            assert n.attrs["type"] == "password", (name, n.attrs)
            assert n.attrs.get("autocomplete") == "new-password", (name, n.attrs)
    for name in SECRET_IDS:
        assert names[name].attrs.get("autocomplete") == "off", (name, names[name].attrs)
    add_user = [n for w, n in inputs if w == "settings.html" and n.attrs.get("name") == "username"
                and n.attrs.get("type") == "text"]
    assert len(add_user) == 1 and add_user[0].attrs.get("autocomplete") == "off", add_user
    print("password fields declare autocomplete; third-party secrets: new-password + password "
          "manager opt-outs, their user names off; the webhook URL is a URL field  OK")


def test_mapping_form_modbus_fields():
    """The Modbus gateway uses no connect banner, close-on string or client buffer, so the
    form shows those only for raw / telnet / rfc2217 (app.js hides and disables a
    data-show-when block); Read-only, kick and priority IPs apply to masters and stay."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    m = MappingConfig.from_dict({"id": "mb1", "name": "gw", "serial": {"port": "COM3"},
                                 "network": {"protocol": "modbus", "port": 502},
                                 "options": {"modbus_response_timeout_s": 0.8}})
    root = parse(tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                            ports=[], ips=[], error=None))

    def conditions(name):
        field = next(n for n in root.walk() if n.attrs.get("name") == name)
        return [a.attrs["data-show-when"] for a in field.ancestors() if "data-show-when" in a.attrs]

    for name in ("opt_banner", "opt_closeon", "network_client_queue_max"):
        assert "network_protocol=raw,telnet,rfc2217" in conditions(name), (name, conditions(name))
    for name in ("network_read_only", "network_kick_old_user", "network_priority_client_ips",
                 "network_allowed_client_ips", "opt_idle_timeout_s"):
        assert not any(c.startswith("network_protocol=") for c in conditions(name)), name
    # plain-format /set only (Sparkplug commands are never retained); the hidden marker
    # sits with the checkbox, so it is posted exactly when the checkbox is offered
    for name in ("mqtt_apply_retained_set", "mqtt_apply_retained_set_shown",
                 "mqtt_unit_status", "mqtt_unit_status_shown", "mqtt_value_format"):
        assert conditions(name) == ["mqtt_payload_format=plain", "network_protocol=modbus"], \
            (name, conditions(name))
    # retained data: plain format, serial lines too (not only Modbus); marker beside it
    for name in ("mqtt_retain", "mqtt_retain_shown"):
        assert conditions(name) == ["mqtt_payload_format=plain", "kind=net"], conditions(name)
    # the Sparkplug primary host: Modbus gateways in Sparkplug B format; its own marker
    assert conditions("mqtt_sparkplug_primary_host_id") == [
        "mqtt_payload_format=sparkplug_b", "network_protocol=modbus", "kind=net"], \
        conditions("mqtt_sparkplug_primary_host_id")
    # the response timeout: Modbus gateways only; the field is its own presence marker
    assert conditions("opt_modbus_response_timeout_s") == ["network_protocol=modbus"]
    # the points' options marker is posted exactly when the points JSON is
    assert conditions("modbus_point_options_shown") == conditions("modbus_points") == [
        "network_protocol=modbus"], conditions("modbus_point_options_shown")
    assert conditions("modbus_point_safety_shown") == ["network_protocol=modbus"]
    # the MQTT version is offered for every mapping with a network side; MQTT 5's settings
    # (and their marker) only while version 5 is selected
    assert conditions("mqtt_protocol") == ["kind=net"], conditions("mqtt_protocol")
    for name in ("mqtt_v5_shown", "mqtt_clean_start", "mqtt_session_expiry_s",
                 "mqtt_message_expiry_s"):
        assert conditions(name) == ["mqtt_protocol=5", "kind=net"], (name, conditions(name))
    older = tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="", ports=[],
                       ips=[], error=None, hide={"mqtt5", "point_safety"})
    for gone in ("mqtt_protocol", "mqtt_v5_shown", "mqtt_clean_start", "\"pulse_ms\"</span>",
                 "modbus_point_safety_shown"):
        assert gone not in older, f"{gone} is in a form shown for a node before 3.1"
    assert "modbus_point_options_shown" in older
    assert '"pulse_ms"</span>' in tpl.render(request=Req, mapping=m, is_new=False, ports=[],
                                             modbus_points_json="", ips=[], error=None)

    def editor_texts(page):
        editor = next(n for n in parse(page).walk() if "data-points-editor" in n.attrs)
        return json.loads(editor.attrs["data-texts"])
    # points.js shows the fields of 3.1 only when the form names them
    assert editor_texts(older)["pulse_ms"] == "" and editor_texts(older)["name"] == "Name"
    shown = editor_texts(tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                                    ports=[], ips=[], error=None))
    assert (shown["pulse_ms"], shown["safe_value"], shown["safe_after_s"]) == (
        "Pulse (ms)", "Safe value", "Safe after (s)"), shown
    field = next(n for n in root.walk() if n.attrs.get("name") == "opt_modbus_response_timeout_s")
    assert field.attrs.get("value") == "0.8" and field.attrs.get("type") == "number", field.attrs
    print("mapping form: banner/close-on/client buffer not offered for modbus; the retained "
          "/set and unit status options only for plain-format points; the response timeout "
          "for modbus  OK")


def test_mapping_form_requests_disable_themselves():
    """The mapping form disables its Save button while it is saved (hx-disabled-elt="find
    button[type=submit]"), which htmx hands down to every request inside the form: one
    that sets no hx-disabled-elt of its own (the Modbus test read) would look for a submit
    button inside itself and log an error in the browser at every click."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    m = MappingConfig.from_dict({"id": "gw1", "name": "gw", "serial": {"port": "COM3"},
                                 "network": {"protocol": "modbus", "port": 502},
                                 "modbus_poll": {"points": [{"name": "t", "fn": 3}]}})
    root = parse(tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                            ports=[], ips=[], error=None))
    form = next(n for n in root.walk() if n.tag == "form")
    inner = [n for n in root.walk()
             if n is not form and ("hx-post" in n.attrs or "hx-get" in n.attrs)]
    assert inner, "the test read button is in the form"
    bad = [n.attrs.get("hx-post") or n.attrs.get("hx-get") for n in inner
           if "hx-disabled-elt" not in n.attrs]
    assert not bad, bad
    print("mapping form: a request inside the form disables what it names, not the form's "
          "Save  OK")


def test_mapping_form_mqtt_tls_fields():
    """The MQTT TLS files sit with the other broker fields (every net mapping that
    publishes: serial lines, plain Modbus, Sparkplug B), under the MQTT fieldset only; the
    CA file field is their presence marker, so it must be posted whenever the others are;
    the key password is a password field; the host name check is ticked by default."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    for stored, checked in (({}, True), ({"tls_check_hostname": False}, False)):
        m = MappingConfig.from_dict({"id": "m1", "name": "m", "serial": {"port": "COM3"},
                                     "mqtt": dict({"enabled": True, "host": "b",
                                                   "base_topic": "t", "tls": True,
                                                   "client_key_password": "pw"}, **stored)})
        out = tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                         ports=[], ips=[], error=None)
        root = parse(out)
        fields = {n.attrs.get("name"): n for n in root.walk() if n.attrs.get("name")}
        # write-only: the stored key password is never in the page, only that there is one
        assert fields["mqtt_client_key_password"].attrs.get("value", "") == "" \
            and 'value="pw"' not in out, fields["mqtt_client_key_password"].attrs
        assert "unchanged" in fields["mqtt_client_key_password"].attrs.get("placeholder", "")
        assert "mqtt_client_key_password_clear" in fields
        for name in ("mqtt_ca_file", "mqtt_client_cert", "mqtt_client_key",
                     "mqtt_client_key_password", "mqtt_tls_check_hostname"):
            conditions = [a.attrs["data-show-when"] for a in fields[name].ancestors()
                          if "data-show-when" in a.attrs]
            assert conditions == ["kind=net"], (name, conditions)
        assert fields["mqtt_client_key_password"].attrs.get("type") == "password"
        assert ("checked" in fields["mqtt_tls_check_hostname"].attrs) == checked, stored
    print("mapping form: MQTT CA / client certificate / key / password / host name check "
          "with the broker fields  OK")


def test_mapping_form_hidden_characters():
    """A banner / close-on string with a NUL, CR or LF can't be shown in its text box (a
    browser shows U+FFFD and drops the line breaks): the form says so next to it."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")

    def hint(options):
        m = MappingConfig.from_dict({"id": "tb1", "name": "plc", "serial": {"port": "COM3"},
                                     "options": options})
        page = tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                          ports=[], ips=[], error=None)
        return page.count("control characters (NUL, CR or LF)")
    assert hint({"closeon": "ctrl-a\x01nil\x00"}) == 1
    assert hint({"closeon": "\r\n", "banner": "x\ny"}) == 2
    assert hint({"closeon": "NO CARRIER", "banner": "Port \\N\\r\\n"}) == 0
    print("mapping form: a banner / close-on string the box can't show is pointed out  OK")


def test_mapping_form_udp_fields():
    """The UDP reply address and peer timeout are offered for UDP only, in one block whose
    timeout field is the presence marker (forms.py _OPTIONAL_FORM_FIELDS), next to a note
    that the allow-list checks a forgeable source address."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    m = MappingConfig.from_dict({"id": "u1", "name": "udp", "serial": {"port": "COM3"},
                                 "network": {"mode": "udp", "port": 4001,
                                             "udp_peer_host": "10.0.0.9", "udp_peer_port": 5000,
                                             "udp_peer_timeout_s": 30}})
    out = tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                     ports=[], ips=[], error=None)
    root = parse(out)
    block = None
    for name, value in (("network_udp_peer_host", "10.0.0.9"), ("network_udp_peer_port", "5000"),
                        ("network_udp_peer_timeout_s", "30")):
        field = next(n for n in root.walk() if n.attrs.get("name") == name)
        assert field.attrs.get("value") == value, (name, field.attrs)
        owner = next(a for a in field.ancestors() if "data-show-when" in a.attrs)
        assert owner.attrs["data-show-when"] == "network_mode=udp", (name, owner.attrs)
        assert block in (None, owner), "one block, shown and posted together"
        block = owner
    assert any(n.tag == "p" for n in block.walk()), "the note belongs to the UDP block"
    assert "source address, which can be forged" in out
    print("mapping form: UDP reply address / peer timeout in one UDP-only block  OK")


def test_number_fields_required():
    """A number field whose blank value the server refuses is `required`, so the browser
    says what is missing before the form is sent (hidden blocks are disabled by app.js,
    so they don't hold the form up); the ones a blank value is fine for are not."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    m = MappingConfig.from_dict({"id": "n1", "name": "n", "serial": {"port": "COM3"}})
    root = parse(tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                            ports=[], ips=[], error=None))
    # (a blank poll interval: no polling, as 0)
    # (a blank Modbus response timeout: the default 1 s; a blank block gap: 0)
    blank_ok = {"network_udp_peer_port", "network_udp_peer_timeout_s", "modbus_poll_interval_s",
                "opt_poll_interval_s", "opt_modbus_response_timeout_s", "modbus_block_gap",
                "serial_rs485_delay_before_tx_ms", "serial_rs485_delay_after_tx_ms",
                "serial_b_rs485_delay_before_tx_ms", "serial_b_rs485_delay_after_tx_ms",
                # (blank: packing off, the default linger, no return to the first target)
                "opt_pack_gap_ms", "opt_pack_max_bytes", "network_port_linger_s",
                "network_failover_return_s",
                # (blank: no pause for a unit that doesn't answer)
                # (... and every read goes to the slave)
                "opt_modbus_holdoff_s", "opt_modbus_cache_ms"}
    # (a <template>'s fields have no name until app.js puts a copy into the form)
    numbers = [n for n in root.walk() if n.tag == "input" and n.attrs.get("type") == "number"
               and n.attrs.get("name")]
    bad = [n.attrs["name"] for n in numbers if ("required" in n.attrs) == (n.attrs["name"] in blank_ok)]
    assert numbers and not bad, bad
    assert {"serial_custom_baud", "network_port", "opt_trace_keep"} <= {n.attrs["name"] for n in numbers}
    print(f"mapping form: {len(numbers) - len(blank_ok)} number fields required, the optional ones not  OK")


def test_mapping_form_rfc2217_restore():
    """'Restore the serial settings when the RFC 2217 client leaves' is offered for RFC 2217
    mappings only, its hidden presence marker in the same block (posted exactly when the
    checkbox is offered), ticked when the option is on."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    for on in (False, True):
        m = MappingConfig.from_dict({"id": "vc1", "name": "vc", "serial": {"port": "COM3"},
                                     "network": {"protocol": "rfc2217", "port": 4001},
                                     "options": {"rfc2217_restore_on_disconnect": on}})
        root = parse(tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                                ports=[], ips=[], error=None))
        owners = []
        for name in ("opt_rfc2217_restore_on_disconnect",
                     "opt_rfc2217_restore_on_disconnect_shown"):
            field = next(n for n in root.walk() if n.attrs.get("name") == name)
            owners.append(next(a for a in field.ancestors() if "data-show-when" in a.attrs))
            if name == "opt_rfc2217_restore_on_disconnect":
                assert ("checked" in field.attrs) is on, field.attrs
        assert owners[0] is owners[1], "the marker and the checkbox share one block"
        assert owners[0].attrs["data-show-when"] == "network_protocol=rfc2217", owners[0].attrs
    print("mapping form: the RFC 2217 restore option, for RFC 2217 mappings only  OK")


def test_mapping_form_port_lock():
    """The port-lock options are offered for each serial side, each with its hidden presence
    marker in the same block (so an older peer's form, which has neither, keeps the stored
    values), ticked when on; the flock box says what it locks."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    for on in (False, True):
        adv = {"tiocexcl": on, "respect_uucp_locks": on}
        m = MappingConfig.from_dict({"id": "sb1", "name": "sb", "kind": "serialbridge",
                                     "serial": {"port": "COM3", "advanced": adv},
                                     "serial_b": {"port": "COM4", "advanced": adv}})
        out = tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                         ports=[], ips=[], error=None)
        root = parse(out)
        for prefix in ("serial_", "serial_b_"):
            fields = {n.attrs["name"]: n for n in root.walk()
                      if n.attrs.get("name", "").startswith(prefix)}
            block = [next(a for a in fields[prefix + name].ancestors() if a.tag == "details")
                     for name in ("port_lock_shown", "tiocexcl", "respect_uucp_locks")]
            assert block[0] is block[1] is block[2], prefix
            for name in ("tiocexcl", "respect_uucp_locks"):
                assert ("checked" in fields[prefix + name].attrs) is on, (prefix, name)
            assert ("open" in block[0].attrs) is on
        assert "Lock the port (flock)" in out and "Exclusive open" not in out
    print("mapping form: the port-lock options for each serial side, with their markers  OK")


def test_mqtt_command_tags():
    """The dashboard tags a Modbus mapping whose writable points take MQTT commands CMD,
    as a warning (CMD ⚠) when its broker connection has no TLS or no username; a read-only
    one is RO and never CMD. The mapping form shows the same warning as a banner."""
    class Req:
        class state:
            csrf_token = "t"
            user = None

    def gw(mid, mqtt=None, writable=True, **network):
        return MappingConfig.from_dict({
            "id": mid, "name": mid, "serial": {"port": "COM3"},
            "network": dict({"protocol": "modbus", "port": 502}, **network),
            "mqtt": dict({"enabled": True, "host": "b", "base_topic": "plant/a"}, **(mqtt or {})),
            "modbus_poll": {"points": [{"name": "pump", "fn": 1, "dtype": "bool",
                                        "writable": writable}]}})
    env = make_templates().env
    rows, form = env.get_template("_mappings_body.html"), env.get_template("_mapping_form.html")

    def row(m):
        out = rows.render(mappings=[m], statuses={}, can_edit=False)
        check_table_contract(out, f"mappings table ({m.id})")
        return out

    def form_of(m):
        return form.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                           ports=[], ips=[], error=None)

    for m in (gw("open"), gw("tls_only", {"tls": True}), gw("user_only", {"username": "u"})):
        out = row(m)
        assert ">CMD ⚠</span>" in out and "tag tag-danger" in out, (m.id, out)
        assert 'class="banner warn"' in form_of(m), m.id
    secure = gw("secure", {"tls": True, "username": "u"})
    out = row(secure)
    assert ">CMD</span>" in out and "tag-danger" not in out, out
    assert 'class="banner warn"' not in form_of(secure)
    read_only = gw("ro", read_only=True)
    assert ">RO</span>" in row(read_only) and ">CMD" not in row(read_only)
    assert 'class="banner warn"' not in form_of(read_only)
    for m in (gw("mqtt_off", {"enabled": False}), gw("no_writable", writable=False)):
        assert ">CMD" not in row(m) and 'class="banner warn"' not in form_of(m), m.id
    print("CMD tag (⚠ without TLS / username) and the form warning follow MQTT writes; "
          "read-only is RO only  OK")


def test_mqtt_tx_tags():
    """A serial mapping that writes MQTT messages on <base_topic>/tx to the device is tagged
    CMD too (CMD ⚠ and a form banner without TLS or a username); read-only or tx off: not."""
    class Req:
        class state:
            csrf_token = "t"
            user = None

    def serial(mid, mqtt=None, **network):
        return MappingConfig.from_dict({
            "id": mid, "name": mid, "serial": {"port": "COM3"},
            "network": dict({"protocol": "raw", "port": 4001}, **network),
            "mqtt": dict({"enabled": True, "host": "b", "base_topic": "lab/scale",
                          "tx_enabled": True}, **(mqtt or {}))})
    env = make_templates().env
    rows, form = env.get_template("_mappings_body.html"), env.get_template("_mapping_form.html")

    def row(m):
        out = rows.render(mappings=[m], statuses={}, can_edit=False)
        check_table_contract(out, f"mappings table ({m.id})")
        return out

    def form_of(m):
        return form.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                           ports=[], ips=[], error=None)

    out = row(serial("open"))
    assert ">CMD ⚠</span>" in out and "tag tag-danger" in out, out
    assert "&lt;topic&gt;/tx are written to the device" in out
    assert 'class="banner warn"' in form_of(serial("open"))
    secure = serial("secure", {"tls": True, "username": "u"})
    assert ">CMD</span>" in row(secure) and "tag-danger" not in row(secure)
    assert 'class="banner warn"' not in form_of(secure)
    for m in (serial("ro", read_only=True), serial("off", {"tx_enabled": False})):
        assert ">CMD" not in row(m) and 'class="banner warn"' not in form_of(m), m.id
    print("CMD tag and the form warning for MQTT writes to a serial mapping (<topic>/tx)  OK")


def test_units_not_answering():
    """A running Modbus gateway whose polled units stopped answering says which, under its
    state; not for units that answer or are not polled yet, nor while the mapping is not
    running (the port being down is said there already)."""
    tpl = make_templates().env.get_template("_mappings_body.html")
    m = MappingConfig.from_dict({"id": "gw", "name": "gw", "serial": {"port": "COM3"},
                                 "network": {"protocol": "modbus", "port": 502}})

    def units(*states):
        return [{"unit": n, "state": st, "cause": "no reply" if st == "offline" else "",
                 "since": None, "errors": 0} for n, st in states]
    for state, unit_states, shown in (
            ("running", [(1, "online"), (2, "offline"), (7, "offline"), (9, "unknown")], "2, 7"),
            ("running", [(1, "online"), (4, "offline")], "4"),
            ("running", [(1, "online"), (2, "unknown")], None),
            ("running", [], None),
            ("reconnecting", [(1, "offline")], None)):
        out = tpl.render(mappings=[m], statuses={"gw": {"state": state, "units": units(*unit_states)}},
                         can_edit=False)
        check_table_contract(out, f"mappings table ({state}, {unit_states})")
        root = parse(out)
        flagged = [n for n in root.walk() if "data-units-offline" in n.attrs]
        if shown is None:
            assert not flagged, (state, unit_states, out)
            continue
        word = "units" if "," in shown else "unit"   # (ngettext: one unit, or several)
        assert len(flagged) == 1 and f"Modbus {word} not answering: {shown}" in out, out
        assert "in 3 polls in a row" in flagged[0].attrs["title"], flagged[0].attrs
    out = tpl.render(mappings=[m], statuses={"gw": {"state": "running"}}, can_edit=False)
    assert "data-units-offline" not in out, "a status without units (an older peer's) works"
    print("dashboard: a running gateway lists the units that stopped answering  OK")


def test_mqtt_not_connected():
    """A mapping whose MQTT publisher has no connection to its broker, or could not start,
    says so under its state, with the reason; not while connected or connecting, nor for
    a status without mqtt (MQTT off, an older peer's)."""
    tpl = make_templates().env.get_template("_mappings_body.html")
    m = MappingConfig.from_dict({"id": "m1", "name": "m1", "serial": {"port": "COM3"},
                                 "mqtt": {"enabled": True, "host": "b", "base_topic": "t"}})
    for mq, shown in (
            ({"state": "down", "broker": "b:1883", "error": "b:1883 refused the connection: "
              "Not authorized"}, "MQTT: no connection to b:1883 (b:1883 refused the "
                                 "connection: Not authorized)"),
            ({"state": "off", "broker": "b:1883", "error": "paho-mqtt is not installed"},
             "MQTT off: paho-mqtt is not installed"),
            ({"state": "connected", "broker": "b:1883", "error": ""}, None),
            ({"state": "connecting", "broker": "b:1883", "error": ""}, None),
            ({}, None), (None, None)):
        st = {"state": "device-missing", "last_error": "no such device"}
        if mq is not None:
            st["mqtt"] = mq
        out = tpl.render(mappings=[m], statuses={"m1": st}, can_edit=False)
        check_table_contract(out, f"mappings table (mqtt {mq})")
        flagged = [n for n in parse(out).walk() if "data-mqtt-down" in n.attrs]
        if shown is None:
            assert not flagged, (mq, out)
            continue
        assert len(flagged) == 1 and html.escape(shown, quote=False) in out, out
        assert "the mapping’s log" in flagged[0].attrs["title"], flagged[0].attrs
    print("dashboard: an MQTT publisher without a broker connection says why  OK")


def test_safe_values_written():
    """A running gateway whose points were written to their safe value names them under
    its state; not while none is written yet, nor for a status without safe (an older
    peer's, a mapping without safe values)."""
    tpl = make_templates().env.get_template("_mappings_body.html")
    m = MappingConfig.from_dict({"id": "gw", "name": "gw", "serial": {"port": "COM3"},
                                 "network": {"protocol": "modbus", "port": 502}})

    def point(name, written):
        return {"name": name, "value": 0, "after_s": 30, "written": written, "error": ""}
    for safe, shown in (
            ({"state": "applied", "points": [point("pump", 1767225600),
                                             point("<b>", 1767225601)]},
             "safe values written: pump, <b>"),
            ({"state": "waiting", "points": [point("pump", 1767225600), point("valve", None)]},
             "safe value written: pump"),
            ({"state": "waiting", "points": [point("pump", None)]}, None),
            ({"state": "ok", "points": [point("pump", None)]}, None), ({}, None), (None, None)):
        st = {"state": "running"}
        if safe is not None:
            st["safe"] = safe
        out = tpl.render(mappings=[m], statuses={"gw": st}, can_edit=False)
        check_table_contract(out, f"mappings table (safe {safe})")
        flagged = [n for n in parse(out).walk() if "data-safe-values" in n.attrs]
        if shown is None:
            assert not flagged, (safe, out)
            continue
        assert len(flagged) == 1 and html.escape(shown, quote=False) in out, out
        assert "safe_after_s" in flagged[0].attrs["title"], flagged[0].attrs
    print("dashboard: a gateway that wrote safe values names the points  OK")


def test_mapping_form_kick_hint():
    """A server mapping with "Kick old client" on and no allow-list says, in its form, that any
    host reaching the port can take the connection over; with an allow-list, or without
    kicking, it says nothing."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")
    for kick, allowed, shown in ((True, [], True), (True, ["10.0.0.0/24"], False),
                                 (False, [], False)):
        m = MappingConfig.from_dict({"id": "kh1", "name": "kh", "serial": {"port": "COM3"},
                                     "network": {"port": 4001, "kick_old_user": kick,
                                                 "allowed_client_ips": allowed}})
        root = parse(tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                                ports=[], ips=[], error=None))
        hint = next((n for n in root.walk() if "data-kick-hint" in n.attrs), None)
        assert (hint is not None) is shown, (kick, allowed)
        if hint is not None:
            owner = next(a for a in hint.ancestors() if "data-show-when" in a.attrs)
            assert owner.attrs["data-show-when"] == "network_mode=server", owner.attrs
    print("mapping form: kick_old_user without an allow-list is pointed out (server mode)  OK")


class Page:
    """The `request` a full page (_shell.html) renders with."""
    class state:
        csrf_token = "t"
        user = None
        lang = "en"

    class url:
        path = "/"
        query = ""

    scope = {"type": "http", "path": "/", "root_path": "", "headers": []}   # (ser2netweb/web/proxy.py)


def dashboard(can_edit=True, cluster_on=False):
    return make_templates().env.get_template("dashboard.html").render(
        request=Page, can_edit=can_edit, cluster_on=cluster_on)


def test_feedback_area():
    """Every page of the shell has the two live regions app.js reports into (status for
    what an action did, alert for what failed), outside <main> so they float over it, and
    the page carries the texts app.js needs for them."""
    root = parse(dashboard())
    region = {n.attrs.get("id"): n for n in root.walk() if n.attrs.get("id") in ("ui-alert", "ui-status")}
    assert region["ui-alert"].attrs.get("role") == "alert", region["ui-alert"].attrs
    assert region["ui-status"].attrs.get("role") == "status", region["ui-status"].attrs
    for n in region.values():
        anc = list(n.ancestors())
        assert any("feedback" in a.classes() for a in anc) and not any(a.tag == "main" for a in anc)
    body = next(n for n in root.walk() if n.tag == "body")
    texts = json.loads(body.attrs["data-i18n"])
    for key in ("dismiss", "stale", "failed", "server_error", "offline", "session_ended", "sign_in"):
        assert texts.get(key), key
    assert "{0}" in texts["failed"] and "{0}" in texts["server_error"], "the status goes in"
    print("feedback area: alert + status live regions on every shell page, texts for app.js  OK")


def test_select_all_shown():
    """"Select all shown" sits in the toolbar, which is always there - not in the table's
    head (hidden on narrow screens, replaced at every refresh) nor in the bulk bar (hidden
    while nothing is ticked) - and only for those who may act; the rows carry their client
    count for the bulk action's question; app.js acts on the rows shown only."""
    root = parse(dashboard())
    box = [n for n in root.walk() if "data-select-shown" in n.attrs]
    assert len(box) == 1 and box[0].attrs.get("type") == "checkbox", box
    anc = list(box[0].ancestors())
    assert any("data-mapping-tools" in a.attrs for a in anc), "in the toolbar"
    assert not any("data-bulk" in a.attrs or a.tag == "thead" for a in anc)
    assert not any("data-select-shown" in n.attrs for n in parse(dashboard(can_edit=False)).walk())
    rows = make_templates().env.get_template("_mappings_body.html").render(
        mappings=mappings(), can_edit=True, statuses={"m1": {"state": "running", "client_count": 3}})
    assert 'data-mid="m1"' in rows and 'data-clients="3"' in rows and 'data-clients="0"' in rows
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    assert "ids: rows.map(" in js and "Array.from(selected)" not in js, "only the rows shown"
    assert "window.confirm(q)" in js, "a bulk action asks first"
    texts = json.loads(next(n for n in root.walk() if n.tag == "body").attrs["data-i18n"])
    for key in ("selected_hidden", "bulk_start", "bulk_stop", "bulk_restart", "bulk_clients",
                "bulk_hidden", "no_match", "show_all"):
        assert texts.get(key), key
    print("select all shown: in the toolbar for operators; rows carry their clients  OK")


def test_actions_hold_a_second_click():
    """A state-changing button is disabled while its request runs (hx-disabled-elt), so a
    second click is not queued and sent afterwards (a second copy, a second restart)."""
    tpl = make_templates().env.get_template("_mappings_body.html")
    rows = parse(tpl.render(mappings=mappings(), statuses={}, can_edit=True))
    cluster = make_templates().env.get_template("_cluster_body.html").render(
        can_edit=True, nodes=[{"name": "peer", "self": False, "source": "auto", "ip": "10.0.0.2",
                               "port": 8080, "addr": "10.0.0.2:8080", "online": True,
                               "caps": ["control", "edit"],
                               "mappings": [{"id": "x1", "name": "a", "enabled": True},
                                            {"id": "x2", "name": "b", "enabled": False}]}])
    acting = [n for root in (rows, parse(cluster)) for n in root.walk()
              if n.tag == "button" and ("hx-post" in n.attrs or "hx-delete" in n.attrs)]
    assert len(acting) == 4 + 3 + 4 + 3, len(acting)   # Stop Restart Copy Delete / Start Copy Delete
    for b in acting:
        assert b.attrs.get("hx-disabled-elt") == "this", b.attrs
    root = parse(dashboard())
    bulk = [n for n in root.walk() if "data-bulk-action" in n.attrs]
    assert len(bulk) == 3 and all(b.attrs.get("hx-disabled-elt") == "this" for b in bulk)
    form = parse(make_templates().env.get_template("_mapping_form.html").render(
        request=Page, mapping=MappingConfig(name=""), is_new=True, modbus_points_json="",
        ports=[], ips=[], error=None))
    f = next(n for n in form.walk() if n.tag == "form")
    assert f.attrs.get("hx-disabled-elt") == "find button[type=submit]", f.attrs
    print("row, peer, bulk and form actions: disabled while their request runs  OK")


def test_polled_controls_keep_their_ids():
    """htmx 2 puts the keyboard focus back after a swap only on an element with an id: every
    control of the polled tables (mappings, fleet view, ports) and of the self-refreshing
    log panel has one, the same in every refresh, unique in the page (the fleet view's are
    prefixed: this node's mappings are listed there too). Each row button is described by
    the mapping's name, so "Stop" says which mapping it stops. (3.11.0) The CAN buses' list
    too, its links (Open, a bus's Edit in its More menu) as well."""
    env = make_templates().env
    tpl = env.get_template("_mappings_body.html")
    out = tpl.render(mappings=mappings(), statuses={}, can_edit=True)
    assert out == tpl.render(mappings=mappings(), statuses={}, can_edit=True)
    nodes = [{"name": "peer", "self": False, "source": "auto", "ip": "fd00::2", "port": 8443,
              "caps": ["control", "edit", "live-settings"], "id": "0123456789abcdef",
              "addr": "[fd00::2]:8443", "online": True,
              "mappings": [{"id": "m1", "name": "same id as here", "enabled": True,
                            "live_change": "changed"},
                           {"id": "x 2", "name": "odd id", "enabled": False}]}]
    cluster = env.get_template("_cluster_body.html").render(can_edit=True, nodes=nodes)
    buses = can_buses()
    can = env.get_template("_can_buses_body.html").render(
        request=Page, buses=buses, statuses=can_statuses(buses), can_operate=True, is_admin=True,
        live={"changes": {"b1": "changed"}, "removed": []})
    ports = env.get_template("_ports_table.html").render(ports=[], hidden=2, show_all=False)
    log = env.get_template("_mapping_log.html").render(mid="m1", mapping_name="a",
                                                      lines=["x"], content_hash="0123")
    ids = []
    for markup in (out, cluster, can, ports, log):
        root = parse(markup)
        every = {n.attrs["id"] for n in root.walk() if n.attrs.get("id")}
        named = {i for i in every if i.endswith("-name")}
        for n in root.walk():
            control = n.tag in ("button", "input") or (
                n.tag == "a" and any("row-actions" in a.classes() for a in n.ancestors()))
            if control and n.attrs.get("type") != "hidden":
                assert n.attrs.get("id"), f"no id: {n.tag} {n.attrs}"
                assert re.fullmatch(r"[A-Za-z0-9_-]+", n.attrs["id"]), n.attrs["id"]
                ids.append(n.attrs["id"])
                if n.attrs["id"].startswith(("m-", "c-", "cb-")) and n.tag in ("button", "a"):
                    told = n.attrs.get("aria-describedby", "").split()
                    assert told and told[-1] in named and set(told) <= every, n.attrs
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    assert {"m-m1-run", "m-m1-edit", "m-m1-more", "c-_fd00__2__8443-m1-run",
            "c-_fd00__2__8443-m1-more", "c-_fd00__2__8443-m1-save-default", "cb-b1-run",
            "c-_fd00__2__8443-m1-history", "cb-b1-more", "cb-b1-edit", "cb-b1-revert",
            "cb-b2-open"} <= set(ids), ids
    print("polled tables and the log panel: stable, unique ids; row buttons name their mapping  OK")


def test_panel_openers_scroll_it_into_view():
    """The form panel sits above the table: every button that opens it (Add, a row's Edit /
    Console / History, a peer's Edit) and the form itself (an error re-render) scroll it into
    view (show:top); the log's and the traces' own refreshes don't (no jumping). Each panel
    has a heading app.js can focus, and the form's error banner is an alert. The log and the
    trace files as History's tabs (?in=history) have no heading of their own, and every call
    of theirs answers into their tab, never #form-panel."""
    env = make_templates().env
    rows = parse(env.get_template("_mappings_body.html").render(
        mappings=[MappingConfig.from_dict({"id": "t1", "name": "t", "serial": {"port": "COM3"},
                                           "options": {"trace_both": "t.log"}})],
        statuses={}, can_edit=True))
    cluster = parse(env.get_template("_cluster_body.html").render(
        can_edit=True, nodes=[{"name": "p", "self": False, "ip": "10.0.0.2", "port": 8080,
                               "addr": "10.0.0.2:8080", "online": True,
                               "caps": ["control", "edit"],
                               "mappings": [{"id": "x1", "name": "a", "enabled": True}]}]))
    openers = [n for root in (rows, cluster, parse(dashboard())) for n in root.walk()
               if n.attrs.get("hx-target") == "#form-panel"]
    # Edit Console History / Edit / Add
    assert len(openers) == 3 + 1 + 1, [o.attrs for o in openers]
    for o in openers:
        assert o.attrs.get("hx-swap") == "innerHTML show:top", o.attrs
    form = parse(env.get_template("_mapping_form.html").render(
        request=Page, mapping=MappingConfig(name="x"), is_new=False, modbus_points_json="",
        ports=[], ips=[], error="Port 4001 is in use"))
    f = next(n for n in form.walk() if n.tag == "form")
    assert f.attrs["hx-swap"] == "innerHTML show:top", f.attrs
    banner = next(n for n in form.walk() if "error" in n.classes())
    assert banner.attrs.get("role") == "alert" and banner.attrs.get("tabindex") == "-1"
    log = parse(env.get_template("_mapping_log.html").render(mid="t1", mapping_name="t",
                                                            lines=[], content_hash="0"))
    traces = parse(env.get_template("_mapping_traces.html").render(mid="t1", mapping_name="t",
                                                                  files=[]))
    console = parse(env.get_template("_console.html").render(mid="t1", mapping_name="t",
                                                            interactive=True))
    gone = parse(env.get_template("_mapping_log.html").render(gone=True))
    for root in (form, log, traces, console, gone):
        title = [n for n in root.walk() if n.attrs.get("id") == "panel-title"]
        assert len(title) == 1 and title[0].tag == "h3" and title[0].attrs.get("tabindex") == "-1"
    for root in (log, traces):
        for n in root.walk():
            if "hx-get" in n.attrs:
                assert n.attrs.get("hx-swap") == "innerHTML", n.attrs
    # the tabs of the History panel (_history_panel.html)
    files = [{"name": "t1-a.log", "size_text": "1 B", "time": "now"}]
    tab_log = parse(env.get_template("_mapping_log.html").render(
        mid="t1", mapping_name="t", lines=["x"], content_hash="0", in_tab=True))
    tab_traces = parse(env.get_template("_mapping_traces.html").render(
        mid="t1", mapping_name="t", files=files, capture_choices=[15], capture_until="now",
        in_tab=True))
    tab_gone = parse(env.get_template("_mapping_log.html").render(gone=True, in_tab=True))
    for root, target in ((tab_log, "#mh-log"), (tab_traces, "#mh-traces"), (tab_gone, "")):
        assert not [n for n in root.walk() if n.attrs.get("id") == "panel-title"
                    or "data-cancel" in n.attrs], "History's heading and Close are the panel's"
        calls = [n for n in root.walk() if {"hx-get", "hx-post", "hx-delete"} & set(n.attrs)]
        assert calls or not target
        for n in calls:
            url = n.attrs.get("hx-get") or n.attrs.get("hx-post") or n.attrs.get("hx-delete")
            assert url.endswith("?in=history") and n.attrs.get("hx-target") == target, n.attrs
            assert n.attrs.get("hx-swap") == "innerHTML", n.attrs
    poll = next(n for n in tab_log.walk() if "every 5s" in n.attrs.get("hx-trigger", ""))
    assert poll.attrs["hx-trigger"] == "every 5s, mhShow", poll.attrs
    print("panel openers and the form scroll the panel into view, its own refreshes don't; "
          "each panel has a focusable heading; History's Log and Trace files tabs answer "
          "into their tab  OK")


def test_history_panel_tabs():
    """A mapping's History panel (the row's History button) is a tablist: Traffic history,
    Log for every role, Trace files for operators (traces hold what is sent to the device).
    Each tab names its panel, which names it back; the first is chosen, the others' panels
    are hidden and load from the calls the row's Log and Trace buttons made (with
    ?in=history) only when they are first shown. The traffic history's own tablist
    (Sessions / Events) is inside its panel; "Open on a page of its own" goes with it. In
    Turkish the tabs are Trafik geçmişi / Günlük / Dosyaya kayıt."""
    from ser2netweb import i18n
    env = make_templates().env
    history = {"key": "m-t1", "label": "t", "kind": "mapping", "content": False,
               "is_admin": False, "modbus": "", "encoding": "", "formats": [],
               "default_mb": 64, "max_mb": 1024, "page": 200}
    tpl = env.get_template("_history_panel.html")
    for traces, want in ((False, ["traffic", "log"]), (True, ["traffic", "log", "traces"])):
        out = tpl.render(mapping_name="t", mid="t1", traces=traces,
                         history=dict(history, content=traces))
        root = parse(out)
        lists = [n for n in root.walk() if n.attrs.get("role") == "tablist"]
        assert len(lists) == 2 and "data-mh-tabs" in lists[0].attrs, [n.attrs for n in lists]
        assert lists[0].attrs.get("aria-label"), "the tab list has a name"
        tabs = [n for n in lists[0].children if n.attrs.get("role") == "tab"]
        assert [t.attrs["data-mh-tab"] for t in tabs] == want, tabs
        assert [t.attrs.get("tabindex") for t in tabs] == ["0"] + ["-1"] * (len(tabs) - 1)
        panels = {n.attrs["id"]: n for n in root.walk()
                  if n.attrs.get("role") == "tabpanel" and "data-mh-panel" in n.attrs}
        assert len(panels) == len(tabs), panels
        for i, t in enumerate(tabs):
            assert t.tag == "button" and t.attrs.get("type") == "button", t.attrs
            p = panels[t.attrs["aria-controls"]]
            assert p.attrs.get("aria-labelledby") == t.attrs["id"], p.attrs
            assert t.attrs["aria-selected"] == ("true" if i == 0 else "false")
            assert ("hidden" in p.attrs) == (i > 0), (t.attrs["id"], p.attrs)
        traffic = panels["mh-traffic"]
        assert any("data-history" in n.attrs for n in traffic.walk()), "the traffic history"
        assert any(n.attrs.get("role") == "tablist" for n in traffic.walk()), "Sessions / Events"
        assert panels["mh-log"].attrs["hx-get"] == "/api/mappings/t1/log?in=history"
        for p in list(panels.values())[1:]:
            assert p.attrs.get("hx-trigger") == "mhLoad", "loaded when first shown"
        assert ("/api/mappings/t1/traces" in out) == traces, "trace files: operators only"
        if traces:
            assert panels["mh-traces"].attrs["hx-get"] == "/api/mappings/t1/traces?in=history"
        link = next(n for n in root.walk() if n.attrs.get("id") == "history-page-link")
        assert link.attrs.get("data-mh-only") == "traffic", link.attrs
        ids = [n.attrs["id"] for n in root.walk() if n.attrs.get("id")]
        assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    tok = i18n.set_language("tr")
    try:
        out = tpl.render(mapping_name="t", mid="t1", traces=True, history=history)
    finally:
        i18n.reset(tok)
    names = re.findall(r'data-mh-tab="\w+">([^<]*)<', out)
    assert names == ["Trafik geçmişi", "Günlük", "Dosyaya kayıt"], names
    # a failed load says so in the tab (history.js puts data-failed there), in Turkish too
    failed = re.search(r'data-failed="([^"]*)"', tpl.render(
        mapping_name="t", mid="t1", traces=False, history=history)).group(1)
    assert failed == "This tab could not be loaded. Choose it again to try once more.", failed
    assert "yeniden seç" in re.search(r'data-failed="([^"]*)"', out).group(1)
    # (what the scripts do with these - the arrow keys, the load when a tab is first shown and
    # again after a failed one, no refresh while hidden - is driven in a browser:
    # test_ui_layout.py history_tab_checks; here only that the hooks are there)
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "history.js"),
              encoding="utf-8").read()
    assert "[data-mh-tabs]" in js and '"ArrowRight"' in js and '"mhLoad"' in js
    app = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"),
               encoding="utf-8").read()
    assert '[role="tabpanel"][hidden]' in app, "no polling in a hidden tab"
    print("History panel: a tablist (traffic history, log, trace files for operators), "
          "each loaded when first shown  OK")


def test_keyboard_and_screen_readers():
    """A checkbox, radio button or file picker shows where the focus is (the border colour
    the other fields get does nothing there); the console can be left with the keyboard
    (xterm keeps Tab and Shift+Tab: app.js lets Shift+Tab go, Tab too in a read-only
    console) and an operator's console says how; the dashboard's counts are live regions;
    the audit log's filters have names; error banners are alerts."""
    env = make_templates().env
    css = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.css"), encoding="utf-8").read()
    rule = re.search(r"input\[type=checkbox\]:focus-visible[^{]*\{([^}]*)\}", css)
    assert rule and "outline: 2px solid" in rule.group(1), "checkboxes need a focus outline"
    for kind in ("radio", "file"):
        assert f"input[type={kind}]:focus-visible" in css, kind
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    assert "attachCustomKeyEventHandler" in js and 'ev.key === "Tab"' in js and "ev.shiftKey" in js
    assert 'promptLabel = tr("terminal_input"' in js, "the console's input has a translated name"
    console = env.get_template("_console.html")
    assert "Shift+Tab leaves the console" in console.render(mid="a", mapping_name="a", interactive=True)
    assert "Shift+Tab" not in console.render(mid="a", mapping_name="a", interactive=False), \
        "a read-only console: Tab leaves it as anywhere else"
    root = parse(dashboard())
    count = next(n for n in root.walk() if "data-filter-count" in n.attrs)
    assert count.attrs.get("role") == "status", count.attrs
    assert next(n for n in root.walk() if "data-bulk-count" in n.attrs).attrs.get("aria-live") == "polite"
    audit = parse(env.get_template("audit.html").render(
        request=Page, filters={"q": "", "action": "", "user": ""}, actions=["login"],
        users=["admin"], qs="", total=0, pages=1, page=1, rows=[]))
    form = next(n for n in audit.walk() if n.tag == "form" and n.attrs.get("action") == "/settings/audit")
    for n in form.walk():
        if n.tag in ("input", "select"):
            assert n.attrs.get("aria-label"), n.attrs
    for name in ("login.html", "setup.html"):
        src = open(os.path.join(ROOT, "ser2netweb", "web", "templates", name), encoding="utf-8").read()
        assert 'class="banner error">' not in src and 'class="banner error" role="alert"' in src, name
    print("focus outlines on checkboxes, a way out of the console, live counts, named audit "
          "filters, error banners as alerts  OK")


def test_console_says_why():
    """The console panel: a Modbus gateway's opens in the hex view (data-mode); the typing
    hint is for the text view only (app.js hides [data-text-only] in the hex view); a
    console that ends says why — a refused handshake (the browser only sees 1006), each
    close code routes/console.py sends — and connects again after a restart; its notices
    (dropped bytes, mapping not running) and those texts are translated (base.html)."""
    from ser2netweb.web.routes import console as routes_console

    tpl = make_templates().env.get_template("_console.html")
    term = next(n for n in parse(tpl.render(mid="a", mapping_name="a", hex_first=True)).walk()
                if n.attrs.get("id") == "term")
    assert term.attrs.get("data-mode") == "hex", term.attrs
    term = next(n for n in parse(tpl.render(mid="a", mapping_name="a", interactive=True)).walk()
                if n.attrs.get("id") == "term")
    assert term.attrs.get("data-mode") == "text", term.attrs
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    assert '"[data-text-only]"' in js and 'n.hidden = mode === "hex"' in js
    assert 'path + "?v=2"' in js, "the page asks for protocol 2"
    for name in ("CLOSE_BUSY", "CLOSE_STOPPED", "CLOSE_ACCESS", "CLOSE_SLOW", "CLOSE_GONE"):
        assert f"case {getattr(routes_console, name)}:" in js, f"app.js does not explain {name}"
    assert "ev.code === %d" % routes_console.CLOSE_STOPPED in js, "connects again after a restart"
    base = open(os.path.join(ROOT, "ser2netweb", "web", "templates", "base.html"), encoding="utf-8").read()
    for key in ("dropped", "ws_not_running", "ws_reconnected", "ws_reconnecting", "ws_refused",
                "ws_busy", "ws_stopped", "ws_access", "ws_slow", "ws_gone"):
        # (a text with a count: a pair of forms, picked by trn)
        assert (f"'{key}': _(" in base and f'tr("{key}"' in js
                or f"'{key}': [_(" in base and f'trn("{key}"' in js), key
    # the console text encoding: the form offers exactly config.CONSOLE_ENCODINGS, for every
    # kind and protocol (no data-show-when), and the panel carries the code page's table
    from ser2netweb.config import CONSOLE_ENCODINGS, console_charset

    class Req:
        class state:
            csrf_token = "t"
            user = None
    m = MappingConfig.from_dict({"id": "e1", "name": "e", "serial": {"port": "COM3"},
                                 "options": {"console_encoding": "cp857"}})
    form = parse(make_templates().env.get_template("_mapping_form.html").render(
        request=Req, mapping=m, is_new=False, modbus_points_json="", ports=[], ips=[], error=None))
    select = next(n for n in form.walk() if n.attrs.get("name") == "opt_console_encoding")
    options = [n for n in select.walk() if n.tag == "option"]
    assert tuple(n.attrs["value"] for n in options) == CONSOLE_ENCODINGS
    assert [n.attrs["value"] for n in options if "selected" in n.attrs] == ["cp857"]
    assert not any("data-show-when" in a.attrs for a in select.ancestors())
    page = tpl.render(mid="a", mapping_name="a", encoding="cp857", charset=console_charset("cp857"))
    term = next(n for n in parse(page).walk() if n.attrs.get("id") == "term")
    assert term.attrs["data-charset"] == console_charset("cp857") and "Text encoding: CP857." in page
    print("console: a Modbus gateway's opens in hex, the typing hint only in the text view, "
          "every close says why (translated), connects again after a restart; the form offers "
          "the text encodings, the panel carries the code page  OK")


def test_unsaved_form_is_guarded():
    """A form shown again after a failed save holds values that are not saved: it comes
    marked dirty (data-dirty), so app.js asks before Cancel, another panel or leaving the
    page throws them away; a fresh form is not (it only gets dirty by being edited)."""
    tpl = make_templates().env.get_template("_mapping_form.html")
    m = MappingConfig(name="x")

    def form(error):
        root = parse(tpl.render(request=Page, mapping=m, is_new=False, modbus_points_json="",
                                ports=[], ips=[], error=error))
        return next(n for n in root.walk() if n.tag == "form")
    assert form("Port 4001 is in use").attrs.get("data-dirty") == "1"
    assert "data-dirty" not in form(None).attrs
    texts = json.loads(next(n for n in parse(dashboard()).walk() if n.tag == "body").attrs["data-i18n"])
    assert texts.get("discard_changes") and texts.get("sign_in_tab")
    js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    assert '"beforeunload"' in js and 'tr("discard_changes"' in js
    print("mapping form: re-shown after a failed save it counts as unsaved; the guard's texts  OK")


def test_app_js_inserts_no_server_html():
    """app.js puts server texts into the page with textContent: the only innerHTML it
    writes is the empty string (closing a panel), and nothing else parses HTML."""
    src = open(os.path.join(ROOT, "ser2netweb", "web", "static", "app.js"), encoding="utf-8").read()
    writes = re.findall(r"\.innerHTML\s*=(?!=)\s*([^;]*);", src)
    assert writes and all(w.strip() == '""' for w in writes), writes
    # (.outerHTML: the property; htmx.ajax's swap: "outerHTML" is htmx swapping a server
    # fragment in, as an hx-swap attribute does)
    for sink in ("insertAdjacentHTML", ".outerHTML", "document.write", "DOMParser", "eval("):
        assert sink not in src, sink
    assert "textContent = text" in src, "feedback messages go in as text"
    print("app.js: server texts as textContent, no HTML sinks  OK")
def test_mapping_form_protocols_and_ignored_settings():
    """UDP offers raw only (app.js hides and disables an <option> whose data-show-when
    doesn't hold, and picks the first one left); the MQTT box says what a Modbus gateway
    publishes; a setting the mapping has but doesn't use is pointed out at the top."""
    import re

    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")

    def render(d):
        m = MappingConfig.from_dict({"id": "pr1", "name": "pr", "serial": {"port": "COM3"}, **d})
        return tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                          ports=[], ips=[], error=None)

    out = render({"network": {"mode": "server", "protocol": "telnet"}})
    select = next(n for n in parse(out).walk() if n.attrs.get("name") == "network_protocol")
    options = {o.attrs["value"]: o.attrs.get("data-show-when")
               for o in select.walk() if o.tag == "option"}
    assert options == {"raw": None, "telnet": "network_mode=server,client",
                       "rfc2217": "network_mode=server,client",
                       "modbus": "network_mode=server,client"}, options
    box = out[out.index('name="mqtt_enabled"'):]
    box = box[:box.index("</label>")]
    assert ('<span data-show-when="network_protocol=raw,telnet,rfc2217">Publish serial lines '
            'to MQTT</span><span data-show-when="network_protocol=modbus">Publish the Modbus '
            'poll points to MQTT (add them below)</span>') in box, box

    def banners(html_text):
        return re.findall(r'<div class="banner warn">(.*?)</div>', html_text)

    assert banners(out) == [], banners(out)
    mqtt = {"enabled": True, "host": "b", "base_topic": "t"}
    # (a bridge's kept MQTT settings: hidden there, so no warning; the REST API names them)
    assert banners(render({"kind": "serialbridge", "serial_b": {"port": "COM4"},
                           "mqtt": mqtt})) == []
    assert "nothing is published" in banners(render(
        {"network": {"protocol": "modbus", "port": 502}, "mqtt": mqtt}))[0]
    assert "no connections to close" in banners(render(
        {"network": {"mode": "udp"}, "options": {"closeon": "BYE"}}))[0]
    print("mapping form: raw only over UDP, the MQTT box per protocol, unused settings "
          "pointed out  OK")


def test_mapping_form_unit_warnings():
    """Poll points on unit 0 (broadcast: never read, written to every slave) or on the
    reserved units 248-255 are kept, and the form says so in a warning naming them
    (escaped); points on 1-247 get none."""
    class Req:
        class state:
            csrf_token = "t"
            user = None
    tpl = make_templates().env.get_template("_mapping_form.html")

    def warnings(units):
        m = MappingConfig.from_dict({
            "id": "uw1", "name": "gw", "serial": {"port": "COM3"},
            "network": {"protocol": "modbus", "port": 502},
            "modbus_poll": {"points": [{"name": f"p<{u}>", "unit": u, "fn": 3, "address": 0,
                                        "dtype": "uint16", "writable": u == 0}
                                       for u in units]}})
        out = tpl.render(request=Req, mapping=m, is_new=False, modbus_points_json="",
                         ports=[], ips=[], error=None)
        for n in (n for n in parse(out).walk() if "data-unit-warning" in n.attrs):
            owner = next(a for a in n.ancestors() if "data-show-when" in a.attrs)
            assert owner.attrs["data-show-when"] == "network_protocol=modbus", owner.attrs
        return [html.unescape(t) for t in
                re.findall(r"<div class=\"banner warn\" data-unit-warning>(.*?)</div>", out)]

    assert warnings([1, 17, 247]) == []
    both = warnings([1, 0, 248, 255])
    assert len(both) == 2, both
    assert "unit 0, the broadcast address: p<0>." in both[0], both[0]
    assert "units 248–255" in both[1] and "p<248>, p<255>." in both[1], both[1]
    out = tpl.render(request=Req, mapping=MappingConfig.from_dict({
        "id": "uw2", "name": "gw", "serial": {"port": "COM3"},
        "network": {"protocol": "modbus", "port": 502},
        "modbus_poll": {"points": [{"name": "<b>x</b>", "unit": 0, "fn": 3, "address": 0,
                                    "dtype": "uint16"}]}}),
        is_new=False, modbus_points_json="", ports=[], ips=[], error=None)
    assert "&lt;b&gt;x&lt;/b&gt;" in out and "<b>x</b>" not in out, "point names are escaped"
    print("mapping form: points on unit 0 / 248-255 named in a warning (escaped); none for "
          "1-247  OK")


# ---------------------------------------------------------------- the CAN pages
def can_buses():
    from ser2netweb.can.config import CanBusConfig
    return [CanBusConfig.from_dict({"id": "b1", "name": "PRODUCTION_LINE_3_CAN_BUS_" + "X" * 30,
                                    "adapter": {"backend": "socketcan", "channel": "can0"},
                                    "bus": {"listen_only": False, "fd": True},
                                    "tx": {"enabled": True}}),
            CanBusConfig.from_dict({"id": "b2", "name": EVIL, "enabled": False,
                                    "adapter": {"backend": "sim", "channel": EVIL}})]


def can_statuses(buses):
    from ser2netweb.can.manager import placeholder_snapshot
    running = dict(placeholder_snapshot(buses[0], "running"),
                   adapter={"name": "can0", "hardware": "Kvaser Leaf v3, serial " + EVIL, "caps": []},
                   link={"state": "error-passive", "up": True, "tec": 136, "rec": 0},
                   sessions=[{"id": 1, "kind": "web", "user": EVIL, "role": "viewer",
                              "peer": "127.0.0.1:5000", "may_tx": False, "rx_frames": 10,
                              "rx_lost": 2, "tx_ok": 0, "tx_refused": 0, "tx_expired": 0,
                              "tx_failed": 0}],
                   locks=[{"kinds": ["tx"], "user": EVIL, "until": 9e9, "note": EVIL}],
                   tx={"enabled": True, "queued": 3, "in_flight": 4, "stuck": True,
                       "stuck_frame": {"id": "123"}, "window": 4},
                   services={"socketcand": {"enabled": True, "state": "listening",
                                            "listen": "127.0.0.1:29536", "max_clients": 8,
                                            "connections": 1, "clients": [{"peer": "10.0.0.5:4000"}],
                                            "frames_in": 1, "frames_out": 2, "refused": 0,
                                            "lost": 0, "tx": False, "error": ""},
                             "slcan": {"enabled": False, "state": "stopped"}})
    running["settings"] = dict(running["settings"], differs=True,
                               actual=dict(running["settings"]["wanted"], bitrate=250000))
    return {"b1": running, "b2": placeholder_snapshot(buses[1])}


def can_page(name, **ctx):
    return make_templates().env.get_template(name).render(request=Page, **ctx)


def test_can_tables():
    """The CAN buses' table and the bus page's clients tab keep the tables' contract (a
    .table-scroll wrapper, phone cards with labels, buttons in their cell); names, adapters,
    errors and lock notes are escaped; a role gets its buttons only; an empty list says what
    a CAN bus is; the polled table's controls keep stable, unique ids."""
    buses = can_buses()
    statuses = can_statuses(buses)
    tpl = make_templates().env.get_template("_can_buses_body.html")
    # (3.11.0) a row as a dashboard row: Stop / Start (operators) and Open on the row, the rest
    # in its More menu: Restart (operators), Edit (a link), Delete apart (admins); a viewer:
    # Open only, no menu; a menu only with items
    rows = {"viewer": [(["open"], []), (["open"], [])],
            "operator": [(["run", "open", "more"], ["restart"]), (["run", "open"], [])],
            "admin": [(["run", "open", "more"], ["restart", "edit", "-", "delete"]),
                      (["run", "open", "more"], ["edit", "-", "delete"])]}
    for role, n_buttons, n_links in (("viewer", 0, 2), ("operator", 4, 2), ("admin", 7, 4)):
        ctx = dict(buses=buses, statuses=statuses, can_operate=role != "viewer",
                   is_admin=role == "admin")
        out = tpl.render(request=Page, **ctx)
        root = check_table_contract(out, f"CAN buses table ({role})")
        assert "<img" not in out and "&lt;img" in out, "names and adapters are escaped"
        buttons = [n for n in root.walk() if n.tag == "button"]
        links = [n for n in root.walk() if n.tag == "a" and n.classes() & {"btn", "menu-item"}]
        assert len(buttons) == n_buttons and len(links) == n_links, (role, len(buttons), len(links))
        assert row_actions(out) == rows[role], (role, row_actions(out))
        for b in buttons + links:
            assert b.attrs.get("id") and b.attrs.get("aria-describedby", "").endswith("-name"), b.attrs
        assert out == tpl.render(request=Page, **ctx), "the same table renders the same"
        assert "FD 2 Mbit/s" in out and "error passive" in out and "TEC 136" in out
    # a live change: its Save as default / Back to default in the menu after a separator; a
    # bus deleted live: both on its row
    live = {"changes": {"b1": "changed"}, "removed": [{"id": "b3", "name": "gone"}]}
    for admin in (True, False):
        out = tpl.render(request=Page, buses=buses, statuses=statuses, can_operate=True,
                         is_admin=admin, live=live)
        check_table_contract(out[out.index('<div class="table-scroll">'):], "CAN buses table with live changes")
        want = [(["run", "open", "more"], ["restart", "edit", "-", "save-default", "revert", "-", "delete"]),
                (["run", "open", "more"], ["edit", "-", "delete"]),
                (["save-default", "revert"], [])] if admin else rows["operator"]
        assert row_actions(out) == want, (admin, row_actions(out))
    out = tpl.render(request=Page, buses=buses, statuses=statuses, can_operate=True, is_admin=True)
    edit = next(n for n in parse(out).walk() if n.attrs.get("id") == "cb-b1-edit")
    assert edit.tag == "a" and edit.attrs.get("href") == "/can/b1/edit", edit.attrs
    acts = {n.attrs["id"]: n.attrs.get("data-can-action") for n in parse(out).walk()
            if n.attrs.get("role") == "menuitem"}
    assert acts == {"cb-b1-restart": "restart", "cb-b1-edit": None, "cb-b1-delete": "delete",
                    "cb-b2-edit": None, "cb-b2-delete": "delete"}, acts
    for admin in (True, False):
        empty = tpl.render(request=Page, buses=[], statuses={}, can_operate=admin, is_admin=admin)
        check_table_contract(empty, "empty CAN buses table")
        assert "A CAN bus here is a CAN adapter plugged into this computer" in empty
        assert ("Plug the adapter in first" in empty) == admin, admin
    clients = can_page("_can_clients.html", bus=buses[0], st=statuses["b1"])
    check_table_contract(clients, "CAN clients tab")
    assert "<img" not in clients and "10.0.0.5:4000" in clients
    print("CAN buses table, clients tab: wrapper, card labels, buttons by role, escaping  OK")


def test_can_header():
    """The bus page's header strip says what is wrong: a lock and its holder's note, a stuck
    transmit path, an adapter in error passive, settings that differ from the wanted ones
    (all escaped)."""
    buses = can_buses()
    head = can_page("_can_header.html", bus=buses[0], st=can_statuses(buses)["b1"])
    assert "<img" not in head and "&lt;img" in head
    for text in ("holds the transmit lock", "Transmission is stuck", "error passive",
                 "The adapter runs other settings than wanted", "250 kbit/s", "TEC 136"):
        assert text in head, text
    stopped = can_page("_can_header.html", bus=buses[1], st=can_statuses(buses)["b2"])
    assert 'data-bus-state="stopped"' in stopped and "banner" not in stopped
    print("CAN bus header: locks, a stuck transmit path, error states, differing settings  OK")


CAN_SCRIPTS = ("can.js", "can-trace.js", "can-signals.js", "can-tools.js", "can-record.js")


def bus_page_ctx(bus, can_operate, is_admin, may_configure):
    import dataclasses

    from ser2netweb.can.config import SERVICE_PORTS, bus_settings
    from ser2netweb.web.routes.can_pages import (BITRATES, DATA_BITRATES, EXPORT_FORMATS,
                                                 modes_offered)
    from ser2netweb.can.bittiming import CONTROLLERS
    from ser2netweb.web.routes.can_toolspec import choice_labels, tool_forms
    st = can_statuses(can_buses())["b1"]
    return dict(bus=bus, st=st, shell_name=bus.id, offered=modes_offered(st, bus),
                controllers=list(CONTROLLERS.values()), tools=tool_forms(),
                scan=tool_forms(("bitrate-scan",)), choice_labels=choice_labels(), me="me",
                live=dataclasses.asdict(bus_settings(bus.bus)), server_url="http://h:8000",
                may_configure=may_configure, services=[(n, getattr(bus.services, n))
                                                       for n in SERVICE_PORTS],
                service_host=lambda ip: ip, bitrates=BITRATES, data_bitrates=DATA_BITRATES,
                export_formats=EXPORT_FORMATS, can_operate=can_operate, is_admin=is_admin,
                mappings=[types.SimpleNamespace(id="m1", name=EVIL)],
                history=history_ctx("c-" + bus.id, bus.name, "can", can_operate, is_admin))


def history_ctx(key, label, kind, content, is_admin):
    """What routes/history.history_context gives a page's History tab."""
    from ser2netweb.history import export as hx
    return {"key": key, "label": label, "kind": kind, "content": content,
            "is_admin": is_admin, "modbus": "" if kind == "can" else "option",
            "encoding": "utf-8",
            "formats": [{"name": f.name, "title": f.title} for f in hx.formats_for(kind, content)],
            "default_mb": 100, "max_mb": 100000, "page": 500}


def test_can_bus_page():
    """The bus page's tabs are a tablist, in four groups (Live, Record, Sending, Setup): each
    tab names its panel, which names it back; the first is selected and the others' panels
    are hidden; a viewer gets no transmit tab and no settings, lending only where the bus
    lends. Its scripts come from /static with the
    cache-buster, none inline; the scripts' texts are on the page, every one they use."""
    from ser2netweb.can.config import CanBusConfig
    lends = CanBusConfig.from_dict({"id": "b3", "name": "lab", "lend": {"enabled": True},
                                    "adapter": {"backend": "socketcan", "channel": "can0"}})
    # (3.10.0) in four groups, in this order: Live, Record, Sending (operators), Setup
    live, setup = ["trace", "ids", "signals"], ["bittiming", "diagnosis", "clients"]
    viewer = live + ["recording", "history", "log"]
    operator = live + ["recording", "replay", "history", "log", "transmit", "simulation", "tools"]
    for bus, args, want in (
            (can_buses()[0], (False, False, False), viewer + setup),
            (can_buses()[0], (True, False, False), operator + setup),
            (can_buses()[0], (True, True, True), operator + ["settings"] + setup),
            (lends, (True, True, True), operator + ["settings"] + setup + ["lending"])):
        root = parse(can_page("can_bus.html", **bus_page_ctx(bus, *args)))
        # each group: a presentation wrapper with a name screen readers don't read (the tabs
        # name themselves) and its tabs
        groups = [n for n in root.walk() if "tab-group" in n.classes()]
        assert len(groups) == (4 if args[0] else 3), len(groups)
        for g in groups:
            assert g.attrs.get("role") == "presentation", g.attrs
            label = next(n for n in g.walk() if "tab-group-k" in n.classes())
            assert label.attrs.get("aria-hidden") == "true", label.attrs
        # (the page's tabs; the History tab has a tablist of its own inside its panel, which
        # can.js leaves alone: it takes the tabs of [data-bus-tabs] only)
        lists = [n for n in root.walk() if n.attrs.get("role") == "tablist"]
        assert len(lists) == 2 and "data-bus-tabs" in lists[0].attrs, [n.attrs for n in lists]
        tabs = [n for n in root.walk() if n.attrs.get("role") == "tab" and "data-tab" in n.attrs]
        assert tabs == [n for n in lists[0].walk() if n.attrs.get("role") == "tab"]
        assert [t.attrs["data-tab"] for t in tabs] == want, [t.attrs["data-tab"] for t in tabs]
        panels = {n.attrs["id"]: n for n in root.walk()
                  if n.attrs.get("role") == "tabpanel" and "data-tab-panel" in n.attrs}
        assert len(panels) == len(tabs), (len(panels), len(tabs))
        inner = [n for n in root.walk() if n.attrs.get("role") == "tab" and "data-h-tab" in n.attrs]
        assert [t.attrs["data-h-tab"] for t in inner] == ["sessions", "events"], inner
        every = {n.attrs["id"]: n for n in root.walk() if n.attrs.get("role") == "tabpanel"}
        for group, where in ((tabs, panels), (inner, every)):
            for i, t in enumerate(group):
                p = where[t.attrs["aria-controls"]]
                assert p.attrs.get("aria-labelledby") == t.attrs["id"], p.attrs
                assert t.attrs["aria-selected"] == ("true" if i == 0 else "false")
                assert ("hidden" in p.attrs) == (i > 0), (t.attrs["id"], p.attrs)
        scripts = [n for n in root.walk() if n.tag == "script"]
        assert all(n.attrs.get("src") for n in scripts), "no inline script (CSP)"
        srcs = [n.attrs["src"] for n in scripts]
        version = asset_version()
        for name in CAN_SCRIPTS:
            assert f"/static/{name}?v={version}" in srcs, name
        ids = [n.attrs["id"] for n in root.walk() if n.attrs.get("id")]
        assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    can_js = open(os.path.join(ROOT, "ser2netweb", "web", "static", "can.js"),
                  encoding="utf-8").read()
    init = can_js[can_js.index("function initTabs(page)"):][:600]
    assert 'page.querySelector("[data-bus-tabs]")' in init and \
        "page.querySelectorAll('[role=\"tab\"]')" not in init, init
    texts: dict = {}   # (can.js merges every [data-can-i18n] element of the page)
    for n in root.walk():
        if "data-can-i18n" in n.attrs:
            texts.update(json.loads(n.attrs["data-can-i18n"]))
    used = set()
    for name in CAN_SCRIPTS:
        src = open(os.path.join(ROOT, "ser2netweb", "web", "static", name), encoding="utf-8").read()
        used |= set(re.findall(r'\b(?:CAN\.)?tn?\(\s*"([a-z0-9_-]+)"', src))
        if "var RESULTS" in src:   # (the plain words of a send's results: "res_" + code)
            part = src[src.index("var RESULTS"):src.index("function resultText")]
            used |= {"res_" + k for k in re.findall(r'^\s*"?([a-z-]+)"?: "', part, re.M)}
    missing = sorted(k for k in used if k not in texts and not k.endswith("_")   # ("res_" + code)
                     and k not in ("offline", "session_ended",
                                                                     "sign_in", "failed", "server_error", "stale"))
    assert not missing, f"texts the CAN scripts use but the page lacks: {missing}"
    print("CAN bus page: a tablist by role, scripts from /static only, every script text there  OK")


def test_can_bittiming_buttons():
    """The Bit timing tab's two ways to use a result, each for who may and each described by
    a hint of its own: "Apply while the bus runs" (PUT .../settings: admins, operators where
    the bus allows it) and "Apply and start the bus afresh" (a PATCH of the bus: admins)."""
    apply_label, save_label = "Apply while the bus runs", "Apply and start the bus afresh"
    for args, want in (((False, False, False), set()),           # viewer
                       ((True, False, False), set()),            # operator, not allowed
                       ((True, False, True), {"bt-apply"}),      # operator where allowed
                       ((True, True, False), {"bt-save"}),       # admin, a lock elsewhere
                       ((True, True, True), {"bt-apply", "bt-save"})):
        out = can_page("can_bus.html", **bus_page_ctx(can_buses()[0], *args))
        root = parse(out)
        by_id = {n.attrs["id"]: n for n in root.walk() if n.attrs.get("id")}
        got = {i for i in ("bt-apply", "bt-save") if i in by_id}
        assert got == want, (args, got)
        for i in got:
            hint = by_id[i].attrs.get("aria-describedby")
            assert hint in by_id and by_id[hint].tag == "p", (i, hint)
        assert (apply_label in out) == ("bt-apply" in got)
        assert (save_label in out) == ("bt-save" in got)
        assert ("Apply while the bus runs: the running adapter takes this bit timing at once"
                in out) == ("bt-apply" in got)
        assert ("Apply and start the bus afresh (admins): this bit timing goes into the bus’s "
                "settings" in out) == ("bt-save" in got)
        assert ("Either way it is a live change of the bus’s settings" in out) == bool(got)
    print("CAN Bit timing tab: Apply while the bus runs / Apply and start the bus afresh by "
          "role, each with its hint  OK")


def test_can_form():
    """The bus form: sent by can.js only (no action, no htmx), every field it sends inside a
    label and inside a section of the form (3.11.0), its hint under it, not in its label's
    text; each data-show-when names a select of the form; the listen-only / take-part choice
    is a required radio pair, open for a new bus and ticked for an existing one; the bar's
    buttons in order, Delete last for an existing bus."""
    from ser2netweb.can.config import CanBusConfig
    from ser2netweb.web.routes.can_pages import form_context, modes_offered
    rules = CanBusConfig.from_dict({
        "id": "b5", "name": "rules", "adapter": {"backend": "sim", "channel": "x"},
        "bus": {"listen_only": False},
        "signals": {"e2e": [{"message": EVIL, "counter": "C", "checksum": "S"}]},
        "alerts": {"enabled": True, "rules": [{"kind": "signal", "message": EVIL,
                                               "signal": "S", "op": "inside"},
                                              {"kind": "silent"}]},
        "mqtt": {"password": "pw-never-shown", "client_key_password": "key-never-shown"}})
    for is_new, bus in ((True, CanBusConfig()), (False, can_buses()[0]), (False, rules)):
        out = can_page("can_form.html", can_operate=True, is_admin=True,
                       **{**form_context(bus, is_new, modes_offered({}, bus)), "auto_is": "socketcan"})
        root = parse(out)
        form = next(n for n in root.walk() if n.tag == "form" and "data-can-form" in n.attrs)
        assert not ({"action", "hx-post", "hx-put", "method"} & set(form.attrs)), form.attrs
        names = {n.attrs.get("name") for n in form.walk() if n.tag == "select"}
        for n in form.walk():
            if "data-k" in n.attrs:
                assert any(a.tag == "label" for a in n.ancestors()), n.attrs
                assert any("fsec" in a.classes() for a in n.ancestors()), n.attrs
            if "data-show-when" in n.attrs:
                assert n.attrs["data-show-when"].split("=")[0] in names, n.attrs
            if n.tag == "span" and "muted" in n.classes():
                assert not any(a.tag == "label" for a in n.ancestors()), "a hint goes under its field"
        bar = next(n for n in form.walk() if "form-bar" in n.classes())
        ids = [n.attrs.get("id") for n in bar.walk() if n.tag in ("button", "a")]
        assert ids == ["can-form-save", "can-form-save-default", None] + ([] if is_new else ["can-form-delete"]), ids
        if not is_new:
            assert {"danger", "bar-apart"} <= bar.children[-1].classes(), bar.children[-1].attrs
        radios = [n for n in form.walk() if n.attrs.get("name") == "bus.listen_only"]
        assert [r.attrs.get("value") for r in radios] == ["true", "false"]
        assert all("required" in r.attrs for r in radios)
        ticked = [r.attrs.get("value") for r in radios if "checked" in r.attrs]
        assert ticked == ([] if is_new else ["false"]), ticked
        assert "<img" not in out
        # the list editors: each row's fields labelled, a template row for new ones
        for n in form.walk():
            if "data-rk" in n.attrs and n.attrs.get("type") != "hidden":
                assert any(a.tag == "label" for a in n.ancestors()), n.attrs
        lists = [n.attrs["data-list"] for n in form.walk() if "data-list" in n.attrs]
        assert lists == ["signals.e2e", "alerts.rules"], lists
        # write-only secrets: never in the page; blank keeps them
        assert "pw-never-shown" not in out and "key-never-shown" not in out
        secrets = [n.attrs["data-k"] for n in form.walk() if "data-secret" in n.attrs]
        assert secrets == ["mqtt.password", "mqtt.client_key_password"], secrets
        clear = [n.attrs["data-secret-clear"] for n in form.walk() if "data-secret-clear" in n.attrs]
        assert clear == (["mqtt.password", "mqtt.client_key_password"] if bus is rules else []), clear
    rows = [n for n in parse(out).walk() if "data-row" in n.attrs]
    assert len(rows) == 2 + 3, "two e2e / alert template rows and three stored rules"
    print("CAN bus form: sent by can.js, labelled fields, the take-part choice required, list "
          "editors, write-only MQTT secrets  OK")


def test_can_recording():
    """The Recording and Replay tabs and the timeline's page: every field the scripts read
    inside a label, each data-when of a trigger names a kind its select offers, mapping and
    bus names escaped, ids unique, the timeline page's scripts from /static only; a viewer
    gets no capture form, no deleting and no trace settings."""
    bus = can_buses()[0]
    for args in ((False, False, False), (True, True, True)):
        out = can_page("can_bus.html", **bus_page_ctx(bus, *args))
        assert "<img" not in out and "&lt;img" in out
        root = parse(out)
        panel = next(n for n in root.walk() if n.attrs.get("id") == "panel-recording")
        ids = [n.attrs["id"] for n in root.walk() if n.attrs.get("id")]
        assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
        for n in panel.walk():
            if n.tag in ("input", "select") and n.attrs.get("type") != "hidden":
                assert any(a.tag == "label" for a in n.ancestors()), n.attrs
        for fs in (n for n in panel.walk() if "data-trigger" in n.attrs):
            kinds = {o.attrs.get("value") for o in fs.walk() if o.tag == "option"
                     and any("data-trig-kind" in a.attrs for a in o.ancestors())}
            for n in fs.walk():
                if "data-when" in n.attrs:
                    assert set(n.attrs["data-when"].split()) <= kinds, (n.attrs, kinds)
        operator = args[0]
        for part in ('id="rec-capture"', 'id="rec-delete-all"', 'id="rec-x-save"',
                     'id="panel-replay"', 'id="rp-form"'):
            assert (part in out) == operator, (part, operator)
        assert ('id="rec-trace"' in out) == args[1]
        if operator:
            assert 'value="m1"' in out, "the mappings for a serial trigger"
    out = can_page("can_timeline.html", buses=can_buses(), me="me", is_admin=False,
                   mappings=[types.SimpleNamespace(id="m1", name=EVIL)], can_operate=True)
    assert "<img" not in out and "&lt;img" in out
    root = parse(out)
    scripts = [n for n in root.walk() if n.tag == "script"]
    srcs = [n.attrs.get("src") or "" for n in scripts]
    assert all(srcs), "no inline script (CSP)"
    assert {f"/static/{name}?v={asset_version()}" for name in ("can.js", "can-record.js")} <= \
        set(srcs), srcs
    ids = [n.attrs["id"] for n in root.walk() if n.attrs.get("id")]
    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    for n in root.walk():
        if n.tag in ("input", "select") and n.attrs.get("type") != "hidden":
            assert any(a.tag == "label" for a in n.ancestors()), n.attrs
    template = next(n for n in root.walk() if "data-tl-rule-template" in n.attrs)
    assert "hidden" in template.attrs and not any(n.attrs.get("id") for n in template.walk()
                                                  if n is not template)
    print("CAN recording, replay and timeline: labelled fields, trigger fields of the kinds "
          "offered, escaping, unique ids, by role  OK")


def test_can_js_inserts_no_server_html():
    """The CAN scripts put server texts into the page with textContent only: no innerHTML
    (but emptying), no other HTML sinks, no eval."""
    for name in CAN_SCRIPTS:
        src = open(os.path.join(ROOT, "ser2netweb", "web", "static", name), encoding="utf-8").read()
        writes = re.findall(r"\.innerHTML\s*=(?!=)\s*([^;]*);", src)
        assert all(w.strip() == '""' for w in writes), (name, writes)
        for sink in ("insertAdjacentHTML", ".outerHTML", "document.write", "DOMParser", "eval(",
                     "new Function"):
            assert sink not in src, (name, sink)
        assert "textContent" in src
    print("CAN scripts: server texts as textContent, no HTML sinks  OK")


def test_console_commands_panel():
    """The console's commands panel (issue #199): its script loads on the dashboard only,
    puts server texts in as text (no HTML sinks), and its texts are on the page; the panel
    is there for a console that types to the device only."""
    src = open(os.path.join(ROOT, "ser2netweb", "web", "static", "console-commands.js"),
               encoding="utf-8").read()
    writes = re.findall(r"\.innerHTML\s*=(?!=)\s*([^;]*);", src)
    assert all(w.strip() == '""' for w in writes), writes
    for sink in ("insertAdjacentHTML", ".outerHTML", "document.write", "DOMParser", "eval(",
                 "new Function"):
        assert sink not in src, sink
    assert "textContent" in src
    env = make_templates().env
    tpl = env.get_template("dashboard.html")
    head = "".join(tpl.blocks["head"](tpl.new_context({"request": None})))
    assert "/static/console-commands.js?v=" in head, "the dashboard loads the panel's script"
    console = env.get_template("_console.html")
    out = console.render(mid="a", mapping_name="<b>x</b>", interactive=True, commands=True,
                         cmd_admin=False, cmd_account=True)
    assert 'id="console-cmds"' in out and 'id="cmds-pane"' in out and "<b>x</b>" not in out
    texts = re.search(r'data-console-i18n="([^"]*)"', out)
    assert texts and json.loads(html.unescape(texts.group(1)))["run"] == "Run"
    for flags in ({"interactive": False, "commands": False}, {"interactive": True}):
        assert "console-cmds" not in console.render(mid="a", mapping_name="a", **flags)
    print("console commands panel: its script on the dashboard, no HTML sinks, its texts on "
          "the page, only on a console that types to the device  OK")


def test_bootenv_pane():
    """The bootloader environment (issue #201): static/bootenv.js loads on the dashboard and
    (3.8.0) on Settings for operators and admins, puts server texts in as text (no HTML
    sinks); the console's button and pane come with a bootloader only (3.8.0: not type
    none; routes/mappings.py says so for operators and admins), naming the mapping, on a
    console that can't type for its stored data only, opened at once from the row;
    Settings → Bootloader profiles has what the script fills, and every text the script
    names; the mapping form's Bootloader part (an admin's) has its data and texts."""
    src = open(os.path.join(ROOT, "ser2netweb", "web", "static", "bootenv.js"),
               encoding="utf-8").read()
    writes = re.findall(r"\.innerHTML\s*=(?!=)\s*([^;]*);", src)
    assert writes and all(w.strip() == '""' for w in writes), writes
    for sink in ("insertAdjacentHTML", ".outerHTML", "document.write", "DOMParser", "eval(",
                 "new Function"):
        assert sink not in src, sink
    env = make_templates().env
    tpl = env.get_template("dashboard.html")
    head = "".join(tpl.blocks["head"](tpl.new_context({"request": None})))
    assert "/static/bootenv.js?v=" in head
    console = env.get_template("_console.html")
    out = console.render(mid="a", mapping_name="<b>x</b>", interactive=True, commands=True,
                         cmd_admin=True, cmd_account=True, bootloader=True)
    assert "data-bootenv-open" in out and 'id="bootenv-pane"' in out and "<b>x</b>" not in out
    assert 'data-mapping="a"' in out and 'data-mapping-name="&lt;b&gt;x&lt;/b&gt;"' in out
    assert 'data-admin="1"' in out and "data-stored-only" not in out
    assert "data-bootenv-autoopen" not in out
    texts = re.search(r'data-bootenv-i18n="([^"]*)"', out)
    assert texts and json.loads(html.unescape(texts.group(1)))["pull"] == "Read from the board"
    # (3.8.0) no bootloader (type none, a viewer): none of it, the commands panel stays
    for flags in ({"interactive": False, "commands": False}, {"interactive": True},
                  {"interactive": True, "commands": True}):
        out2 = console.render(mid="a", mapping_name="a", **flags)
        assert "bootenv-pane" not in out2 and "data-bootenv" not in out2, flags
    # a console that can't type: its stored data (no commands panel); the row's button
    out2 = console.render(mid="a", mapping_name="a", interactive=False, commands=False,
                          bootloader=True, bootloader_open=True)
    assert 'data-stored-only="1"' in out2 and 'id="bootenv-pane"' in out2, out2
    assert "data-bootenv-autoopen" in out2 and "console-cmds" not in out2
    # the mapping form's Bootloader part: an admin's (routes/mappings.py), this node's form
    form = env.get_template("_mapping_form.html")
    from ser2netweb.config import MappingConfig
    from ser2netweb.web.routes.forms import form_context
    req = types.SimpleNamespace(state=types.SimpleNamespace(csrf_token="t", lang="en", user=None))
    data = {"mapping": "m1", "board": {"type": "custom", "options": {}, "custom": {},
                                       "credentials": {"webhook_url": "********"}},
            "problem": "", "default": None, "profiles": [], "choices": {}}
    base = form_context(MappingConfig(name="m"), [], [], is_new=False)
    page = form.render(request=req, **base, bootloader=data)
    part = re.search(r'data-bootloader="([^"]*)"', page)
    assert part and json.loads(html.unescape(part.group(1))) == data
    assert '<option value="custom" selected>' in page and "data-bootenv-i18n" in page
    assert "data-be-form-body" in page and "data-be-type" in page and "data-be-form-msg" in page
    for ctx in ({"bootloader": None}, {"bootloader": data, "remote": {
            "host": "h", "port": 1, "id": "m1", "addr": "h:1"}}):
        assert "data-bootloader" not in form.render(request=req, **{**base, **ctx}), ctx
    # (3.8.0) the Bootloader page is gone: Settings loads the script for operators and
    # admins only, and its section has the parts the script fills
    assert "bootenv.html" not in env.list_templates()
    assert "/bootenv" not in env.loader.get_source(env, "_shell.html")[0]
    settings = env.get_template("settings.html")
    for role, loads in (("viewer", False), ("operator", True), ("admin", True)):
        ctx = settings.new_context({"request": None, "me": types.SimpleNamespace(role=role)})
        head = "".join(settings.blocks["head"](ctx))
        assert ("/static/bootenv.js?v=" in head) == loads, (role, head)
    source = env.loader.get_source(env, "settings.html")[0]
    section = source[source.index('id="bootloader-profiles"'):]
    section = section[:section.index("</section>")]
    for part in ('data-bootenv-settings', 'data-be-msg', 'data-be="profiles"', 'data-be="editor"',
                 'data-be="bulk"', 'data-be="settings"', 'data-be-preview', 'be-preview-note',
                 "{% if is_admin %}"):
        assert part in section, part
    # (inside {% if is_operator %}: a viewer's Settings has no trace of it)
    from jinja2 import nodes
    gates = [n for n in env.parse(source).find_all(nodes.If)
             if isinstance(n.test, nodes.Name) and n.test.name == "is_operator"
             and any('id="bootloader-profiles"' in d.data
                     for b in n.body for d in b.find_all(nodes.TemplateData))]
    assert len(gates) == 1 and any("_bootenv_texts.html" in str(getattr(b, "template", ""))
                                   for b in gates[0].find_all(nodes.Include)), gates
    assert '{% include "_bootenv_texts.html" %}' in source
    # a preview (3.6.0): Settings and the pane carry the badge and the note to the guide
    texts = json.loads(html.unescape(texts.group(1)))
    assert texts["preview"] == "Preview" and texts["guide_url"].endswith(
        "/docs/user-guide/bootloader.md"), texts
    assert texts["preview_note"] == "validated on U-Boot in QEMU; real boards pending"
    assert 't("preview")' in src and 't("guide_url")' in src and "be-preview-note" in src
    # every text the script names is on the page (t("key"); "state_" + … and the like are
    # the keys with that start)
    starts = set(re.findall(r'\bt\("(\w+_)" \+', src))
    for key in set(re.findall(r'\bt\("(\w+)"', src)) - starts:
        assert key in texts, key
    for start in starts:
        assert any(k.startswith(start) for k in texts), start
    tr = json.load(open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8"))
    assert tr["Preview"] == "Önizleme"
    # the guide link (3.6.1): a web page as the URL parser reads it, never another kind of
    # link or one with a control character the parser drops; run with node where it is
    link = re.search(r"\n  function webLink\(value\) \{.*?\n  \}\n", src, re.S)
    assert link and "webLink(t(\"guide_url\"))" in src, "the guide link goes through webLink"
    cases = {"https://github.com/o/r/blob/main/docs/GUIDE.md#x": True,
             "http://gitea.lan/o/r/blob/main/docs/GUIDE.md": True,
             "HTTPS://Example.org/Docs": True, "/docs/GUIDE.md": True,
             "/\t/evil.example/": False, "javascript:alert(1)": False,
             " JavaScript:alert(1)": False, "data:text/html,x": False, "": False,
             "https://ok.example/\u0000x": False, "vbscript:x": False}
    node = shutil.which("node")
    if node:
        script = ('var window = {location: {href: "https://node.example/s2n/bootenv"}};'
                  + link.group(0) + "console.log(JSON.stringify(JSON.parse(process.argv[1])"
                  ".map(webLink)));")
        got = json.loads(subprocess.run([node, "-e", script, json.dumps(list(cases))],
                                        capture_output=True, text=True, check=True,
                                        timeout=60).stdout)
        for (value, ok), out in zip(cases.items(), got):
            assert bool(out) == ok and (not ok or out.startswith(("http://", "https://"))), \
                (value, out)
        assert got[3] == "https://node.example/docs/GUIDE.md", got[3]
    print("bootloader environment: its script on the dashboard and on Settings (operators, "
          "admins), what its section there needs, every text it names, no HTML sinks, "
          "the console's button and pane with a bootloader only (its stored data where the "
          "console can't type), the form's part, the guide link a web "
          f"page only{'' if node else ' (node not here: its cases not run)'}  OK")


# a stand-in for the browser's DOM (only what static/bootenv.js uses) and the scenes of
# test_bootenv_dom, run with node; prints what it found as JSON
BOOTENV_DOM_JS = r"""
function El(tag) {
  this.tagName = String(tag).toUpperCase(); this.children = []; this.attrs = {};
  this.parentNode = null; this.className = ""; this._text = ""; this.hidden = false;
  this.disabled = false; this.checked = false; this.selected = false; this.value = "";
  this.type = ""; this.href = ""; this._ls = {}; this._opts = 0;
  var self = this;
  this.classList = {toggle: function (c, on) {
    var k = self.className.split(" ").filter(function (x) { return x && x !== c; });
    if (on) k.push(c);
    self.className = k.join(" ");
  }};
}
El.prototype.appendChild = function (c) {
  if (c.parentNode) c.parentNode.removeChild(c);
  c.parentNode = this;
  this.children.push(c);
  if (this.tagName === "SELECT" && c.tagName === "OPTION") {
    if (c.selected || !this._opts) this.value = c.value;
    this._opts++;
  }
  return c;
};
El.prototype.removeChild = function (c) {
  this.children.splice(this.children.indexOf(c), 1);
  c.parentNode = null;
  return c;
};
Object.defineProperty(El.prototype, "textContent", {
  get: function () { return this._text + this.children.map(function (c) { return c.textContent; }).join(""); },
  set: function (v) {
    this.children.forEach(function (c) { c.parentNode = null; });
    this.children = []; this._text = String(v); this._opts = 0;
    if (this.tagName === "SELECT") this.value = "";
  }});
Object.defineProperty(El.prototype, "innerHTML", {
  get: function () { return this.textContent; },
  set: function (v) { if (v !== "") throw new Error("markup put in: " + v); this.textContent = ""; }});
Object.defineProperty(El.prototype, "firstChild", {get: function () { return this.children[0] || null; }});
El.prototype.setAttribute = function (k, v) {
  this.attrs[k] = String(v);
  if (k === "class") this.className = String(v);
};
El.prototype.getAttribute = function (k) { return k in this.attrs ? this.attrs[k] : null; };
El.prototype.removeAttribute = function (k) { delete this.attrs[k]; };
El.prototype.addEventListener = function (t, f) { (this._ls[t] = this._ls[t] || []).push(f); };
El.prototype.fire = function (t) { (this._ls[t] || []).forEach(function (f) { f({target: this}); }, this); };
El.prototype.click = function () { if (!this.disabled) this.fire("click"); };
El.prototype.contains = function (x) { for (; x; x = x.parentNode) if (x === this) return true; return false; };
El.prototype.scrollIntoView = function () {};
El.prototype.matches = function (sel) {
  var m = /^(\w+)?(?:#([\w-]+))?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/.exec(sel);
  if (!m) throw new Error("selector " + sel);
  return (!m[1] || this.tagName === m[1].toUpperCase()) && (!m[2] || this.attrs.id === m[2]) &&
    (!m[3] || (m[3] in this.attrs && (m[4] === undefined || this.attrs[m[3]] === m[4])));
};
El.prototype.querySelectorAll = function (sel) {
  var out = [];
  (function walk(n) { n.children.forEach(function (c) { if (c.matches(sel)) out.push(c); walk(c); }); })(this);
  return out;
};
El.prototype.querySelector = function (sel) { return this.querySelectorAll(sel)[0] || null; };
function make(tag, attrs, parent) {
  var e = new El(tag);
  Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
  if (attrs && attrs.hidden) e.hidden = true;
  if (parent) parent.appendChild(e);
  return e;
}
var document = {
  readyState: "complete", _ls: {},
  createElement: function (t) { return new El(t); },
  createTextNode: function (s) { var n = new El("#text"); n._text = String(s); return n; },
  querySelector: function (s) { return this.body.querySelector(s); },
  getElementById: function (id) { return this.body.querySelector("#" + id); },
  addEventListener: function (t, f) { (this._ls[t] = this._ls[t] || []).push(f); },
  settle: function () { (this._ls["htmx:afterSettle"] || []).forEach(function (f) { f(); }); },
  // an event to the document's listeners; whether one prevented its default
  fire: function (t, detail, extra) {
    var ev = Object.assign({detail: detail, defaultPrevented: false,
                            preventDefault: function () { ev.defaultPrevented = true; }}, extra || {});
    (this._ls[t] || []).forEach(function (f) { f(ev); });
    return ev;
  }
};
var AJAX = [], TRIG = [], NOTES = [];   // htmx.ajax / htmx.trigger / the feedback area
var window = {location: {href: "https://node.example/s2n/"}, confirm: function () { return true; },
              prompt: function () { return "from-snap"; },
              htmx: {ajax: function (m, url, o) { AJAX.push([m, url, o.target]); },
                     trigger: function (el, ev) { TRIG.push(ev); }},
              feedback: {show: function (key, kind, text) { NOTES.push([kind, text]); }}};
var setTimeout = function () { return 0; }, clearTimeout = function () {};
var ROUTES = {}, CALLS = [], HELD = null;   // HELD: an array, the answers wait there
function fetch(url, opts) {
  var key = opts.method + " " + url, body = opts.body ? JSON.parse(opts.body) : undefined;
  CALLS.push([opts.method, url, body]);
  var r = typeof ROUTES[key] === "function" ? ROUTES[key](body) : ROUTES[key];
  if (r === undefined) r = [404, {error: "not_found", detail: "no route: " + key}];
  if (!Array.isArray(r)) r = [200, r];
  var answer = {ok: r[0] < 300, status: r[0], headers: {get: function () { return null; }},
                text: function () { return Promise.resolve(JSON.stringify(r[1])); }};
  if (HELD) return new Promise(function (done) { HELD.push(function () { done(answer); }); });
  return Promise.resolve(answer);
}
var TEXTS = //@TEXTS@;
document.body = make("body");
make("div", {"data-bootenv-i18n": TEXTS}, document.body);

//@SOURCE@

function settle() {
  var n = 0;
  return new Promise(function (done) { (function next() { if (++n > 30) done(); else setImmediate(next); })(); });
}
function texts(nodes) { return nodes.map(function (n) { return n.textContent; }); }
function byText(root, tag, text) {
  var hit = root.querySelectorAll(tag).filter(function (n) { return n.textContent === text; });
  if (!hit.length) throw new Error("no " + tag + " " + JSON.stringify(text));
  return hit[0];
}
function last(method, url) {
  var hit = CALLS.filter(function (c) { return c[0] === method && c[1] === url; });
  return hit.length ? hit[hit.length - 1] : null;
}
function page(admin) {
  var body = make("body");
  make("div", {"data-bootenv-i18n": TEXTS}, body);
  var sec = make("section", {id: "bootloader-profiles", "data-bootenv-settings": "", "data-admin": admin ? "1" : "0"}, body);
  if (admin) make("button", {"data-be-new": ""}, sec);
  make("p", {"data-be-msg": ""}, sec);
  ["profiles", "editor", "bulk", "settings"].forEach(function (k) {
    make("div", {"data-be": k, hidden: k === "editor" || k === "bulk"}, sec);
  });
  document.body = body;
  document.settle();
  return sec;
}
function console_(admin) {
  var body = make("body");
  make("div", {"data-bootenv-i18n": TEXTS}, body);
  make("aside", {id: "console-cmds", "data-mapping": "m1", "data-mapping-name": "Board-1",
                 "data-admin": admin ? "1" : "0"}, body);
  var open = make("button", {"data-bootenv-open": ""}, body);
  var pane = make("section", {id: "bootenv-pane", hidden: true}, body);
  document.body = body;
  document.settle();
  open.click();
  return pane;
}
var LEGACY = {name: "lab", type: "uboot", description: "lab", vars: {ipaddr: "{ip}"},
  params: [{name: "ip"}], used_by: ["m1"], used_by_names: ["Board-1"], legacy_board: true,
  options: {method: "B", ram_addr: "${loadaddr}", protected: ["ethaddr"], volatile: ["ver"],
            save: true, reboot_verify: false, prompt: "=> ", char_delay_ms: 5, line_delay_ms: 0,
            echo: true, line_max: 256, max_args: 16, timeout_s: 10,
            autoboot: {regex: "x", key: "space", timeout_s: 30},
            reset: {method: "webhook", webhook_mode: "single"}, linux: {user: "root"}},
  credentials: {stop_string: "", login_password: "********", webhook_url: "********"}};
var CUSTOM = {name: "cli", type: "custom", description: "", vars: {}, params: [],
  options: {method: "B"}, custom: {set: "set {name} {value}"}, credentials: {}};
var MAPPINGS = {mappings: [
  {id: "m1", name: "Board-1", supported: true, default: "lab", bootloader: {type: "uboot"}},
  {id: "m2", name: "Board-2", supported: true, default: null},
  {id: "m3", name: "Plain", supported: true, default: null, bootloader: {type: "none"}}]};
function row(tr) {   // a table row: its buttons
  return texts(tr.querySelectorAll("button"));
}

(async function () {
  var R = {};
  // ---- Settings → Bootloader profiles: an operator reads, an admin edits
  ROUTES = {
    "GET /api/bootenv/profiles": {profiles: [LEGACY, CUSTOM]},
    "GET /api/bootenv/settings": {reset_queue: {in_flight: 1, gap_s: 1, wait_max_s: 300},
                                  power_on_pending: {}, power_store_unreadable: "power-on.json is damaged"},
    "GET /api/bootenv/mappings": MAPPINGS,
    "PUT /api/bootenv/profiles/lab": function (b) { return [200, Object.assign({}, LEGACY, {warnings: []})]; },
    "PUT /api/bootenv/profiles/cli": function (b) { return [200, Object.assign({}, CUSTOM, {warnings: []})]; },
    "POST /api/bootenv/profiles": function (b) { return [201, Object.assign({}, b, {warnings: []})]; }};
  for (var admin of [false, true]) {
    CALLS.length = 0;   // (each run's own calls)
    var sec = page(admin);
    await settle();
    var who = admin ? "admin" : "op", out = R[who] = {};
    var profiles = sec.querySelector('[data-be="profiles"]'), queue = sec.querySelector('[data-be="settings"]');
    out.rows = sec.querySelector('[data-be="profiles"]').querySelectorAll("tr").map(row);
    out.queue = {buttons: texts(queue.querySelectorAll("button")),
                 disabled: queue.querySelectorAll("input").map(function (i) { return i.disabled; }),
                 text: queue.textContent};
    byText(profiles.querySelectorAll("tr")[0], "button", admin ? "Edit" : "View").click();
    await settle();
    var ed = sec.querySelector('[data-be="editor"]');
    var areas = ed.querySelectorAll("textarea");
    out.editor = {hidden: ed.hidden, text: ed.textContent,
                  passwords: ed.querySelectorAll("input").filter(function (i) { return i.type === "password"; }).length,
                  fields: ed.querySelectorAll("input").length + areas.length + ed.querySelectorAll("select").length,
                  disabled: ed.querySelectorAll("textarea").concat(ed.querySelectorAll("select")).every(function (c) { return c.disabled; }),
                  buttons: texts(ed.querySelectorAll("button")),
                  options: JSON.parse(areas[areas.length - 1].value)};
    if (admin) {
      byText(ed, "button", "Save").click();
      await settle();
      out.put = last("PUT", "/api/bootenv/profiles/lab")[2];
      byText(profiles.querySelectorAll("tr")[1], "button", "Edit").click();
      await settle();
      byText(sec.querySelector('[data-be="editor"]'), "button", "Save").click();
      await settle();
      out.put_custom = last("PUT", "/api/bootenv/profiles/cli")[2];
      sec.querySelector("[data-be-new]").click();
      await settle();
      ed = sec.querySelector('[data-be="editor"]');
      out.new_text = ed.textContent;
      ed.querySelectorAll("input")[0].value = "fresh";
      byText(ed, "button", "Save").click();
      await settle();
      out.post = last("POST", "/api/bootenv/profiles")[2];
    }
    byText(profiles.querySelectorAll("tr")[0], "button", "Several boards…").click();
    await settle();
    var bulk = sec.querySelector('[data-be="bulk"]');
    out.bulk = {hidden: bulk.hidden, title: bulk.querySelector("h3").textContent,
                selects: bulk.querySelectorAll("select").map(function (s) { return s.value; }),
                modes: bulk.querySelectorAll("select")[2].children.length,
                boards: texts(bulk.querySelectorAll("label")).filter(function (t) { return /Board|Plain/.test(t); })};
  }
  // ---- the console's pane: snapshots, compare, jobs
  ROUTES = {
    "GET /api/mappings/m1/bootenv/default": {mapping: "m1", default: {profile: "lab", mode: "merge",
      values: {ip: "10.0.0.5"}}, latest: null, diff: null, problem: "", dirty: null, power_on_pending: null},
    "GET /api/bootenv/snapshots?mapping=m1": {snapshots: [
      {id: "aaaaaaaaaaa1", taken: 1700000100, kind: "after", count: 30, identity: {"serial#": "S1"}},
      {id: "aaaaaaaaaaa0", taken: 1700000000, kind: "pull", count: 29, identity: {}}]},
    "GET /api/bootenv/snapshots?mapping=m2": {snapshots: [
      {id: "bbbbbbbbbbb0", taken: 1700000050, kind: "pull", count: 28, identity: {}}]},
    "GET /api/bootenv/snapshots?mapping=m4": {snapshots: [
      {id: "ddddddddddd0", taken: 1700000070, kind: "pull", count: 27, identity: {}}]},
    // (the admin's run: Board-1 without a default environment)
    "GET /api/bootenv/mappings": function () {
      var list = MAPPINGS.mappings.map(function (m) {
        return m.id === "m1" && paneAdmin ? Object.assign({}, m, {default: null}) : m;
      });
      return {mappings: list.concat([{id: "m4", name: "Board-4", supported: true, default: null}])};
    },
    "GET /api/bootenv/profiles/lab": {name: "lab", options: {protected: ["eth*addr", "serial#"]}},
    // (with the default: also protected variables, which the pane leaves out)
    "POST /api/bootenv/diff": function (b) {
      var diff = [{name: "ipaddr", change: "changed", a: "10.0.0.5", b: "10.0.0.6"}];
      if (b.b["default"]) diff.push({name: "eth1addr", change: "changed", a: "x", b: "y"},
                                    {name: "serial#", change: "removed", a: "S1", b: null});
      return {a: "snapshot x", b: "y", diff: diff};
    },
    "POST /api/bootenv/profiles": [201, {name: "from-snap"}],
    "GET /api/bootenv/jobs?mapping=m1": {jobs: [
      {id: "j1", state: "running", title: "Read the board", started: 1700000200, mapping_name: "Board-1"},
      {id: "j0", state: "done", title: "Apply lab", started: 1700000100, mapping_name: "Board-1", result: {detail: "ok"}}]},
    "GET /api/bootenv/jobs": {jobs: [
      {id: "j1", state: "running", title: "Read the board", started: 1700000200, mapping_name: "Board-1"},
      {id: "j9", state: "failed", title: "Read the board", started: 1, mapping_name: "Old board"}]},
    "POST /api/bootenv/jobs/j1/stop": {},
    "GET /api/bootenv/jobs/j0?transcript=0": {id: "j0", state: "done", result: {detail: "ok",
      bootenv: {op: "pull", vars: {a: "1"}}}}};
  var paneAdmin = false;
  for (var admin of [false, true]) {
    CALLS.length = 0;   // (each run's own calls)
    paneAdmin = admin;
    var pane = console_(admin);
    await settle();
    var who = admin ? "admin" : "op", out = R["pane_" + who] = {};
    out.hidden = pane.hidden;
    out.buttons = texts(pane.querySelectorAll("button"));
    out.info = pane.textContent;
    byText(pane, "button", "Snapshots").click();
    await settle();
    var trs = pane.querySelectorAll("tr");
    out.snap_rows = trs.length;
    out.snap_buttons = row(trs[1]);
    var form = pane.querySelectorAll("div").filter(function (d) { return d.className === "be-compare"; })[0];
    var sel = form.querySelectorAll("select");   // this board's, with, its other, board, theirs
    out.cmp = {a: sel[0].value, kinds: sel[1].children.map(function (o) { return o.value; }),
               b: sel[2].value, boards: sel[3].children.map(function (o) { return o.value; }),
               theirs: sel[4].children.map(function (o) { return o.value; }),
               hidden: form.querySelectorAll("label").map(function (l) { return l.hidden; })};
    byText(form, "button", "Show the differences").click();
    await settle();
    out.diff_this = last("POST", "/api/bootenv/diff")[2];
    sel[1].value = "other";
    sel[1].fire("change");
    byText(form, "button", "Show the differences").click();
    await settle();
    out.diff_latest = last("POST", "/api/bootenv/diff")[2];
    out.heads = texts(pane.querySelectorAll("th")).slice(-3);
    sel[4].value = "bbbbbbbbbbb0";
    byText(form, "button", "Show the differences").click();
    await settle();
    out.diff_theirs = last("POST", "/api/bootenv/diff")[2];
    out.heads_theirs = texts(pane.querySelectorAll("th")).slice(-3);
    // Board-2, Board-4, Board-2 again while the first answer is still on its way: only the
    // last one fills the list
    HELD = [];
    ["m2", "m4", "m2"].forEach(function (id) { sel[3].value = id; sel[3].fire("change"); });
    var held = HELD;
    HELD = null;
    held.forEach(function (go) { go(); });
    await settle();
    out.stale = {asked: held.length, theirs: sel[4].children.map(function (o) { return o.value; })};
    if (out.cmp.kinds.indexOf("default") >= 0) {   // (a chosen snapshot with the default)
      sel[0].value = "aaaaaaaaaaa0";
      sel[1].value = "default";
      sel[1].fire("change");
      out.default_hidden = form.querySelectorAll("label").map(function (l) { return l.hidden; });
      byText(form, "button", "Show the differences").click();
      await settle();
      out.default_profile = !!last("GET", "/api/bootenv/profiles/lab");
      out.diff_default = last("POST", "/api/bootenv/diff")[2];
      var tables = pane.querySelectorAll("table").filter(function (x) { return x.className === "grid be-diff"; });
      var rows = tables[tables.length - 1].querySelectorAll("tr").slice(1);
      out.default_rows = rows.map(function (tr) { return tr.children[0].textContent; });
      out.heads_default = texts(pane.querySelectorAll("th")).slice(-3);
    }
    if (admin) {
      byText(pane.querySelectorAll("tr")[1], "button", "Save as a profile…").click();
      await settle();
      out.save_as = last("POST", "/api/bootenv/profiles")[2];
    }
    byText(pane, "button", "Jobs").click();
    await settle();
    trs = pane.querySelectorAll("tr");
    out.jobs = trs.map(function (tr) { return [tr.textContent, row(tr)]; });
    out.transcript = pane.querySelectorAll("a").map(function (a) { return a.href; });
    byText(trs[0], "button", "Stop").click();
    await settle();
    out.stopped = !!last("POST", "/api/bootenv/jobs/j1/stop");
    byText(trs[1], "button", "Details").click();
    await settle();
    out.details = !!last("GET", "/api/bootenv/jobs/j0?transcript=0");
    var scope = pane.querySelectorAll("select")[0];
    scope.value = "all";
    scope.fire("change");
    await settle();
    out.all = !!last("GET", "/api/bootenv/jobs") && pane.textContent.indexOf("Old board") >= 0;
  }
  // ---- (3.8.0) a console that can't type: what is stored; opened at once from the row
  ROUTES["GET /api/mappings/m1/bootenv/default"] = {mapping: "m1", default: null, latest: null,
    diff: null, problem: "", dirty: null, power_on_pending: {state: "pending", mapping_name: "Board-1",
    error: "HTTP 500", tries: 2, token: "tk"}};
  for (var admin of [false, true]) {
    var body = make("body");
    make("div", {"data-bootenv-i18n": TEXTS}, body);
    make("button", {"data-bootenv-open": "", "data-mapping": "m1", "data-mapping-name": "Board-1",
                    "data-admin": admin ? "1" : "0", "data-stored-only": "1",
                    "data-bootenv-autoopen": ""}, body);
    var pane = make("section", {id: "bootenv-pane", hidden: true}, body);
    document.body = body;
    document.settle();
    await settle();
    R["stored_" + (admin ? "admin" : "op")] = {hidden: pane.hidden,
      buttons: texts(pane.querySelectorAll("button")), text: pane.textContent};
  }

  // ---- (3.8.0) the mapping form's Bootloader part
  var OPTIONS = {prompt: "=> ", char_delay_ms: 0, line_delay_ms: 0, echo: true, line_max: 256,
    max_args: 16, timeout_s: 10, autoboot: {regex: "stop autoboot", key: "space", timeout_s: 30},
    reset: {method: "webhook", command: "reset", active: true, pulse_ms: 200, webhook_mode: "single",
            webhook_method: "POST", webhook_body: "", off_method: "POST", off_body: "",
            on_method: "POST", on_body: "", off_s: 5, settle_s: 0},
    linux: {user: "root", shell_prompt: "", sudo: false, fw_printenv: "fw_printenv",
            fw_setenv: "fw_setenv", tmp_dir: "/tmp"}};
  var DATA = {mapping: "m9", problem: "", rev: "r1",
    board: {type: "uboot", options: OPTIONS, custom: {set: "setenv {name} {value}", delete: "setenv {name}",
            save: "saveenv", read: "printenv", read_regex: "^(?P<name>[^=]+)=(?P<value>.*)$",
            factory: "", quote: "single", errors: []},
            credentials: {stop_string: "", login_password: "", webhook_url: "********",
                          webhook_off_url: "", webhook_on_url: "", webhook_header: "********"}},
    "default": {profile: "lab", values: {ip: "10.0.0.5"}, mode: "merge",
                expect: {"serial#": "S1", board: "som"}},
    profiles: [{name: "lab", type: "uboot", params: [{name: "ip", kind: "ipv4"}], ram_addr: "${loadaddr}", problem: ""},
               {name: "cli", type: "custom", params: [], ram_addr: "", problem: ""},
               {name: "lab2", type: "uboot", params: [{name: "ip"}, {name: "pick", kind: "choice",
                choices: ["a", "b"], "default": "a"}], ram_addr: "0x82000000", problem: ""},
               {name: "broken", type: "uboot", params: [], ram_addr: "", problem: "bad"}],
    choices: {reset: ["none", "command", "dtr", "rts", "webhook"], key: ["space", "enter", "ctrl-c", "text"],
              webhook_mode: ["single", "two_step"], webhook_method: ["POST", "GET", "PUT"],
              quote: ["none", "single", "double", "backslash"], mode: ["merge", "exact"]}};
  // the form as _mapping_form.html renders it, shown (htmx settles it); `reshown`: the
  // server's form after a refused save (data-dirty)
  function mform(data, reshown) {
    var body = make("body");
    var panel = make("div", {id: "form-panel"}, body);
    var form = make("form", reshown ? {"class": "mform", "data-dirty": "1"} : {"class": "mform"}, panel);
    make("input", {name: "name"}, form).value = "Board-9";
    make("input", {name: "serial_baudrate"}, form).value = "115200";
    var box = make("fieldset", {"data-bootloader-form": "", "data-bootloader": JSON.stringify(data)}, form);
    var sel = new El("select");
    sel.setAttribute("data-be-type", "");
    ["none", "uboot", "custom"].forEach(function (v) {
      var o = new El("option"); o.value = v; o.selected = v === data.board.type; sel.appendChild(o);
    });
    box.appendChild(sel);
    make("p", {"data-be-form-msg": "", hidden: true}, box);
    make("div", {"data-be-form-body": ""}, box);
    make("div", {"data-bootenv-i18n": TEXTS}, box);
    document.body = body;
    document.settle();
    return {form: form, box: box, panel: panel};
  }
  function at(f, path) {
    var x = f.box.querySelector('[data-be-path="' + path + '"]');
    if (!x) throw new Error("no field " + path);
    return x;
  }
  function put(f, path, value) {   // typed or picked
    var x = at(f, path);
    if (x.type === "checkbox") { x.checked = value; x.fire("change"); }
    else { x.value = value; x.fire(x.tagName === "SELECT" ? "change" : "input"); }
  }
  function touch(f) {   // a field of the mapping itself changed
    f.form.querySelector('input[name="serial_baudrate"]').value = "57600";
  }
  // the mapping's form sent (by `by`, a button): its answer, then the swap — or "skipped"
  // when the script sent only the Bootloader part
  function submit(f, status, id, by) {
    document.fire("submit", null, {submitter: by || null});
    var detail = {elt: f.form};
    if (document.fire("htmx:beforeRequest", detail).defaultPrevented) return "skipped";
    detail.xhr = {status: status, getResponseHeader: function (h) { return h === "X-Mapping-Id" ? id : null; }};
    document.fire("htmx:beforeSwap", detail);
    if (status < 300) f.panel.removeChild(f.form);
    return "sent";
  }
  function errorsAt(f, path) {   // the reasons shown at a field
    return at(f, path).parentNode.querySelectorAll("span").filter(function (x) {
      return x.getAttribute("data-be-err") !== null;
    }).map(function (x) { return x.textContent; });
  }
  function ours() {   // the board and default calls of this run
    return CALLS.filter(function (c) { return /bootloader|bootenv\/default/.test(c[1]); });
  }
  function shownIn(f) {   // the fields shown (not hidden themselves or by a parent in the part)
    return f.box.querySelectorAll("[data-be-path]").filter(function (x) {
      for (var n = x; n && n !== f.box; n = n.parentNode) if (n.hidden) return false;
      return true;
    }).map(function (x) { return x.getAttribute("data-be-path"); });
  }
  var BOARD_OK = function (b) { return [200, {board: b}]; }, DEF_OK = function (b) { return [200, {default: b}]; };
  ROUTES = {"PUT /api/mappings/m9/bootloader": BOARD_OK, "PUT /api/mappings/m9/bootenv/default": DEF_OK,
            "DELETE /api/mappings/m9/bootenv/default": [200, {default: null}],
            "PUT /api/mappings/new1/bootloader": BOARD_OK};
  var Fm = R.form = {};
  CALLS.length = 0;
  var f = mform(DATA);
  Fm.secrets = f.box.querySelectorAll("[data-be-secret]").map(function (l) { return [l.getAttribute("data-be-secret"), l.textContent]; });
  Fm.secret_values = f.box.querySelectorAll("input").filter(function (i) { return /credentials/.test(i.getAttribute("data-be-path") || ""); })
    .map(function (i) { return [i.value, i.attrs.placeholder || ""]; });
  Fm.clear_boxes = f.box.querySelectorAll("[data-be-clear]").map(function (x) { return x.getAttribute("data-be-clear"); });
  Fm.profiles = at(f, "default.profile").children.map(function (o) { return o.value; });
  Fm.ram = at(f, "default.ram_addr").attrs.placeholder;
  Fm.shown = shownIn(f);
  Fm.body_hidden = f.box.querySelector("[data-be-form-body]").hidden;
  Fm.clean = f.form.getAttribute("data-dirty");
  submit(f, 200, "m9");   // nothing changed: nothing more is sent
  await settle();
  Fm.unchanged = ours();
  // the board: a prompt, the autoboot stopped by a text (its secret typed), the header removed
  f = mform(DATA);
  put(f, "board.options.prompt", "U-Boot> ");
  put(f, "board.options.autoboot.key", "text");
  Fm.shown_stop = shownIn(f).indexOf("board.credentials.stop_string") >= 0;
  put(f, "board.credentials.stop_string", "st0p");
  var clr = f.box.querySelector('[data-be-clear="webhook_header"]'); clr.checked = true; clr.fire("change");
  put(f, "board.options.char_delay_ms", "5");
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.board_only = ours();
  Fm.notes_ok = NOTES.slice(); Fm.trig = TRIG.slice();
  // the default environment only: a value, ethaddr; another profile and its values
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "default.values.ip", "10.0.0.7");
  put(f, "default.expect.ethaddr", "02:00:00:00:00:09");
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.default_only = ours();
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "default.profile", "lab2");
  Fm.ram2 = at(f, "default.ram_addr").attrs.placeholder;
  Fm.params2 = f.box.querySelectorAll("[data-be-path]").map(function (x) { return x.getAttribute("data-be-path"); })
    .filter(function (p) { return p.indexOf("default.values.") === 0; });
  put(f, "default.values.pick", "b");
  put(f, "default.mode", "exact");
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.default_other = ours();
  // the board refused (its path: a field), then the default: the form again, the reason there
  CALLS.length = 0; NOTES.length = 0; AJAX.length = 0;
  ROUTES["PUT /api/mappings/m9/bootloader"] = [400, {error: "validation", path: "board.credentials.webhook_off_url",
    message: "is needed for this webhook reset", detail: "board.credentials.webhook_off_url: is needed for this webhook reset"}];
  f = mform(DATA);
  put(f, "board.options.reset.webhook_mode", "two_step");
  Fm.shown_two = shownIn(f).filter(function (p) { return /reset|credentials\.webhook/.test(p); });
  put(f, "default.values.ip", "10.0.0.8");
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.refused = {calls: ours(), notes: NOTES.slice(), ajax: AJAX.slice()};
  f = mform(DATA);   // (the form again: the board as stored)
  var bad = at(f, "board.credentials.webhook_off_url");
  Fm.again = {mode: at(f, "board.options.reset.webhook_mode").value, ip: at(f, "default.values.ip").value,
              invalid: bad.attrs["aria-invalid"], at: bad.parentNode.querySelectorAll("span")
                .filter(function (x) { return x.getAttribute("data-be-err") !== null; }).map(function (x) { return x.textContent; }),
              msg: [f.box.querySelector("[data-be-form-msg]").hidden, f.box.querySelector("[data-be-form-msg]").textContent],
              dirty: f.form.getAttribute("data-dirty")};
  ROUTES["PUT /api/mappings/m9/bootloader"] = BOARD_OK;
  ROUTES["PUT /api/mappings/m9/bootenv/default"] = [400, {error: "validation", path: "values.ip",
    message: "must be an IPv4 address", detail: "values.ip: must be an IPv4 address"}];
  CALLS.length = 0; AJAX.length = 0;
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.default_refused = {calls: ours().map(function (c) { return c[0] + " " + c[1]; }), ajax: AJAX.length};
  f = mform(DATA);
  Fm.default_again = {at: at(f, "default.values.ip").parentNode.querySelectorAll("span")
    .filter(function (x) { return x.getAttribute("data-be-err") !== null; }).map(function (x) { return x.textContent; }),
    ip: at(f, "default.values.ip").value};
  ROUTES["PUT /api/mappings/m9/bootenv/default"] = DEF_OK;
  // no default environment any more: DELETE; type none: the board only (its settings kept)
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "default.profile", "");
  Fm.shown_nodefault = shownIn(f).filter(function (p) { return p.indexOf("default.") === 0; });
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.deleted = ours();
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "board.type", "none");
  Fm.none_hidden = f.box.querySelector("[data-be-form-body]").hidden;
  put(f, "default.values.ip", "10.0.0.9");   // (hidden: kept as stored)
  touch(f);
  submit(f, 200, "m9");
  await settle();
  Fm.none = ours();
  // another type: its profiles, the commands of the other bootloader
  f = mform(DATA);
  put(f, "board.type", "custom");
  Fm.custom = {profiles: at(f, "default.profile").children.map(function (o) { return o.value; }),
               shown: shownIn(f).filter(function (p) { return p.indexOf("board.custom.") === 0; }).length};
  // refused as a whole (400: the mapping was not saved): what was typed is shown again
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "board.options.prompt", "=>> ");
  touch(f);
  submit(f, 400, null);
  f = mform(DATA);
  Fm.reshown = {prompt: at(f, "board.options.prompt").value, msg: f.box.querySelector("[data-be-form-msg]").hidden,
                calls: ours().length, dirty: f.form.getAttribute("data-dirty")};
  // a new mapping: saved under the id its save names
  CALLS.length = 0;
  var fresh = JSON.parse(JSON.stringify(DATA));
  fresh.mapping = ""; fresh.rev = ""; fresh["default"] = null; fresh.board.type = "none";
  fresh.board.credentials = {stop_string: "", login_password: "", webhook_url: "", webhook_off_url: "",
                             webhook_on_url: "", webhook_header: ""};
  fresh.board.options.reset.method = "none";
  f = mform(fresh);
  Fm.fresh_hidden = f.box.querySelector("[data-be-form-body]").hidden;
  put(f, "board.type", "uboot");
  put(f, "board.options.reset.method", "dtr");
  Fm.shown_dtr = shownIn(f).filter(function (p) { return /reset/.test(p); });
  submit(f, 200, "new1");
  await settle();
  Fm.fresh = ours();

  // ---- only the Bootloader part changed (the mapping's fields as shown): the mapping is
  // not sent (its save would apply it again), the part alone is saved, the form closes
  ROUTES["PUT /api/mappings/m9/bootloader"] = BOARD_OK;
  CALLS.length = 0; NOTES.length = 0; AJAX.length = 0; TRIG.length = 0;
  f = mform(DATA);
  put(f, "board.options.prompt", "U-Boot> ");
  var only = Fm.only = {sent: submit(f, 200, "m9")};
  await settle();
  only.calls = ours(); only.closed = !f.panel.firstChild; only.notes = NOTES.slice();
  only.ajax = AJAX.length; only.trig = TRIG.slice(); only.dirty = f.form.getAttribute("data-dirty");
  // ... but "Apply and save as default", a changed mapping field, a form the server showed
  // again and a new mapping send the mapping
  var asDefault = new El("button");
  asDefault.setAttribute("name", "save_default");
  Fm.sent = [];
  [[false, asDefault, DATA], [true, null, DATA], ["reshown", null, DATA],
   [false, null, Object.assign({}, DATA, {mapping: ""})]].forEach(function (c) {
    f = mform(c[2], c[0] === "reshown");
    put(f, "board.options.prompt", "U-Boot> ");
    if (c[0] === true) touch(f);
    Fm.sent.push(submit(f, 400, null, c[1]));
  });
  await settle();
  // refused: said, and the reason at its field, the form open; changed meanwhile: its
  // revision is taken, so saving again replaces that change
  CALLS.length = 0; NOTES.length = 0; AJAX.length = 0;
  ROUTES["PUT /api/mappings/m9/bootloader"] = [400, {error: "validation", path: "board.options.prompt",
    message: "is longer than 64 characters", detail: "board.options.prompt: is longer than 64 characters"}];
  f = mform(DATA);
  put(f, "board.options.prompt", "x");
  var inPlace = Fm.in_place = {sent: submit(f, 200, "m9")};
  await settle();
  inPlace.open = f.panel.contains(f.form); inPlace.ajax = AJAX.length; inPlace.notes = NOTES.slice();
  inPlace.at = errorsAt(f, "board.options.prompt");
  ROUTES["PUT /api/mappings/m9/bootloader"] = [409, {error: "changed", rev: "r2",
    detail: "The bootloader settings of this mapping were changed meanwhile"}];
  submit(f, 200, "m9");
  await settle();
  inPlace.changed = [f.panel.contains(f.form), errorsAt(f, "board.options.prompt")];
  ROUTES["PUT /api/mappings/m9/bootloader"] = BOARD_OK;
  CALLS.length = 0;
  submit(f, 200, "m9");
  await settle();
  inPlace.again = {calls: ours().map(function (c) { return [c[0], c[1], c[2].rev]; }),
                   closed: !f.panel.firstChild, errors: f.box.querySelectorAll("[data-be-err]").length};
  // another type: a default environment of the other type goes (DELETE) unless a profile
  // of the new type is chosen; back to its type, it is the default again
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "board.type", "custom");
  var note = function () { var n = f.box.querySelector("[data-be-default-note]"); return n.hidden ? "" : n.textContent; };
  var retype = Fm.retype = {profile: at(f, "default.profile").value, note: note(),
    offered: at(f, "default.profile").children.map(function (o) { return o.value; })};
  submit(f, 200, "m9");
  await settle();
  retype.calls = ours().map(function (c) { return c[0] + " " + c[1]; });
  CALLS.length = 0;
  f = mform(DATA);
  put(f, "board.type", "custom");
  put(f, "board.type", "uboot");
  Fm.retype_back = {profile: at(f, "default.profile").value, note: note()};
  submit(f, 200, "m9");
  await settle();
  Fm.retype_back.calls = ours().length;
  // profiles that can't be used: listed, not offered (said why); one whose parameters
  // are no list shows none; a default stored for the other type is said
  var odd = JSON.parse(JSON.stringify(DATA));
  odd.profiles.push({name: "weird", type: "uboot", params: "x", ram_addr: "", problem: ""},
                    {name: "bad2", type: "custom", params: [{name: 3}], ram_addr: "", problem: "unknown fields: x"});
  f = mform(odd);
  Fm.listed = at(f, "default.profile").children.map(function (o) { return [o.value, !!o.disabled, o.textContent]; });
  put(f, "default.profile", "weird");
  Fm.weird = shownIn(f).filter(function (p) { return p.indexOf("default.values.") === 0; });
  odd.board.type = "custom";
  f = mform(odd);
  Fm.mismatch = {listed: at(f, "default.profile").children.map(function (o) { return o.textContent; }),
                 note: note()};

  console.log(JSON.stringify(R));
})().catch(function (e) { console.error(e && e.stack || e); process.exit(1); });
"""


def test_bootenv_dom():
    """(3.8.0) static/bootenv.js on a stand-in for the browser's DOM, run with node where it
    is: the mapping form's Bootloader part (no secret's value in it, whether one is set and
    a way to remove it; the fields of the type, profile, autoboot stop and reset chosen;
    after the mapping's save, only what changed — the board with PUT .../bootloader first,
    with the revision the form was opened at, then the default environment with PUT or
    DELETE —, under a new mapping's id; a refusal said, the form again with what was typed
    and the reason at its field; a form the server showed again keeps what was typed; only
    the Bootloader part changed: the mapping is not sent, the part is saved, a refusal shown
    in place, a 409's revision taken; another bootloader type drops a default of the other
    type unless one of its own is chosen; profiles that can't be used are listed, not
    offered); a console that can't type (opened at once,
    its stored data only); Settings → Bootloader profiles for an operator (read only: view, apply to several
    boards; the reset queue disabled) and an admin (edit, delete, save; the queue's save and
    the power alarm's acknowledgement); the profile editor shows no board settings (prompt,
    pacing, autoboot, reset, Linux login, a custom dialect, secrets), only a 3.7 profile's
    note, and sends a 3.7 profile's board settings back unchanged; the console's pane lists
    the board's snapshots (an admin saves one as a profile or deletes it), compares one with
    another of the board's, another board's latest or chosen one (never a board of type
    none; only the last answer fills a board's list) or the default environment (only
    where the mapping has one; in merge mode, without the protected variables), and lists
    the board's or every board's jobs (details, transcript, stop). Each run checks only the
    calls it made."""
    node = shutil.which("node")
    if not node:
        print("SKIP: node not found: the bootloader pages' DOM cases not run")
        return
    env = make_templates().env
    out = env.get_template("_console.html").render(mid="a", mapping_name="a", interactive=True,
                                                   commands=True, cmd_admin=True, cmd_account=True,
                                                   bootloader=True)
    texts = html.unescape(re.search(r'data-bootenv-i18n="([^"]*)"', out).group(1))
    src = open(os.path.join(ROOT, "ser2netweb", "web", "static", "bootenv.js"),
               encoding="utf-8").read()
    script = BOOTENV_DOM_JS.replace("//@TEXTS@", json.dumps(texts)).replace("//@SOURCE@", src)
    with tempfile.TemporaryDirectory() as tmp:   # (a file: a command line is too short)
        path = os.path.join(tmp, "bootenv_dom.js")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(script)
        run = subprocess.run([node, path], capture_output=True, text=True, timeout=120,
                             encoding="utf-8")
    assert run.returncode == 0, run.stderr[-3000:]
    got = json.loads(run.stdout)
    own = {"method", "ram_addr", "protected", "volatile", "save", "reboot_verify"}
    board_words = ("Secrets", "webhook", "Autoboot stop", "Linux login", "Templates of a custom")
    for who in ("op", "admin"):
        r, admin = got[who], who == "admin"
        acts = ["Edit", "Several boards…", "Delete"] if admin else ["View", "Several boards…"]
        assert r["rows"] == [acts, acts], r["rows"]
        assert all(d is not admin for d in r["queue"]["disabled"]) and "ALARM" in r["queue"]["text"]
        assert ("Save" in r["queue"]["buttons"]) is admin, r["queue"]
        ed = r["editor"]
        assert not ed["hidden"] and ed["passwords"] == 0 and ed["fields"] == 6, ed
        assert "connection settings from 3.7" in ed["text"], ed["text"]
        assert not any(w in ed["text"] for w in board_words), ed["text"]
        assert set(ed["options"]) == own, ed["options"]
        assert ed["disabled"] is not admin and ed["buttons"] == (["Save", "Close"] if admin else ["Close"])
        bulk = r["bulk"]
        assert not bulk["hidden"] and bulk["title"] == "Apply to several boards: lab", bulk
        assert bulk["selects"] == ["profile", "lab", "merge"] and bulk["modes"] == (3 if admin else 1)
        assert [b.strip() for b in bulk["boards"]] == ["Board-1 (lab)", "Board-2"], bulk   # (no type none)
    r = got["admin"]
    put = r["put"]   # (no secret, no template: a 3.7 profile's board settings go back as they are)
    assert set(put) == {"type", "description", "vars", "params", "options"}, put
    assert put["options"]["reset"] == {"method": "webhook", "webhook_mode": "single"}
    assert put["options"]["prompt"] == "=> " and put["options"]["method"] == "B", put["options"]
    assert r["put_custom"]["custom"] == {"set": "set {name} {value}"}, r["put_custom"]
    assert "connection settings from 3.7" not in r["new_text"]
    assert r["post"] == {"name": "fresh", "type": "uboot", "description": "", "vars": {},
                         "params": [], "options": {}}, r["post"]
    for who in ("op", "admin"):
        r, admin = got["pane_" + who], who == "admin"
        assert not r["hidden"] and {"Snapshots", "Jobs", "Several boards…"} <= set(r["buttons"])
        assert '{"ip":"10.0.0.5"}' in r["info"], r["info"]   # (the default's values)
        assert r["snap_rows"] == 3, r
        assert r["snap_buttons"] == (["View", "Save as a profile…", "Delete"] if admin else ["View"])
        # (a default environment only where the mapping has one: the operator's run)
        kinds = ["this", "other"] + ([] if admin else ["default"])
        assert r["cmp"] == {"a": "aaaaaaaaaaa1", "kinds": kinds, "b": "aaaaaaaaaaa0",
                            "boards": ["m2", "m4"], "theirs": ["", "bbbbbbbbbbb0"],
                            "hidden": [False, False, False, True, True]}, r["cmp"]
        mine = {"snapshot": "aaaaaaaaaaa1"}
        assert r["diff_this"] == {"a": mine, "b": {"snapshot": "aaaaaaaaaaa0"}}, r["diff_this"]
        assert r["diff_latest"] == {"a": mine, "b": {"latest": "m2"}}, r["diff_latest"]
        assert r["heads"][1].startswith("Board-1 · ") and r["heads"][1].endswith(" · after")
        assert r["heads"][2] == "Board-2 · its latest snapshot", r["heads"]
        assert r["diff_theirs"] == {"a": mine, "b": {"snapshot": "bbbbbbbbbbb0"}}
        assert r["heads_theirs"][2].startswith("Board-2 · ") and r["heads_theirs"][2].endswith(" · read")
        assert r["stale"] == {"asked": 3, "theirs": ["", "bbbbbbbbbbb0"]}, r["stale"]   # (once)
        if not admin:
            assert r["default_hidden"] == [False, False, True, True, True], r["default_hidden"]
            assert r["default_profile"], "the profile's protected variables were read"
            assert r["diff_default"] == {"a": {"snapshot": "aaaaaaaaaaa0"}, "b": {"default": "m1"},
                                         "only_b": True}, r["diff_default"]
            assert r["default_rows"] == ["ipaddr (changed)"], r["default_rows"]   # (protected out)
            assert r["heads_default"][1].endswith(" · read"), r["heads_default"]
            assert r["heads_default"][2] == "Default environment “lab”", r["heads_default"]
        else:
            assert "diff_default" not in r
        if admin:
            assert r["save_as"] == {"name": "from-snap", "from_snapshot": "aaaaaaaaaaa1"}
        assert [b for _t, b in r["jobs"]] == [["Details", "Stop"], ["Details"]], r["jobs"]
        assert r["transcript"][1:] == ["/api/bootenv/jobs/j1/transcript",
                                       "/api/bootenv/jobs/j0/transcript"], r["transcript"]
        assert r["stopped"] and r["details"] and r["all"], r
    # (3.8.0) a console that can't type: opened at once (the row's button), what is stored
    # only — no job, not even an admin's power-on request sent again from here
    for who in ("op", "admin"):
        r = got["stored_" + who]
        assert not r["hidden"], r
        assert r["buttons"] == ["Close", "Compare with the default", "Snapshots", "Jobs"], r
        assert "can’t type to the device" in r["text"] and "power-on request" in r["text"], r
    # (3.8.0) the mapping form's Bootloader part
    f = got["form"]
    # secrets: never a value in the page, whether one is set, a way to remove a set one
    assert f["secret_values"] == [["", ""], ["", "•••••• (unchanged)"], ["", ""], ["", ""],
                                  ["", "•••••• (unchanged)"], ["", ""]], f["secret_values"]
    assert dict(f["secrets"])["webhook_url"] == "Reset webhook URL set", f["secrets"]
    assert dict(f["secrets"])["stop_string"].endswith(" not set"), f["secrets"]
    assert f["clear_boxes"] == ["webhook_url", "webhook_header"], f["clear_boxes"]
    # the profiles of the board's type that can be used (and the one assigned); the fields
    # shown for a single webhook reset, the stop string only for a stop by text
    assert f["profiles"] == ["", "lab", "lab2", "broken"] and not f["body_hidden"], f
    assert (f["ram"], f["ram2"]) == ("${loadaddr}", "0x82000000"), (f["ram"], f["ram2"])
    assert f["clean"] is None, "a form nobody touched is no unsaved one"
    shown = f["shown"]
    for path in ("board.type", "default.profile", "default.values.ip", "default.expect.serial#",
                 "board.options.prompt", "board.options.autoboot.key",
                 "board.credentials.webhook_url", "board.credentials.webhook_header",
                 "board.options.linux.user", "board.options.max_args"):
        assert path in shown, path
    for path in ("board.credentials.stop_string", "board.options.reset.command",
                 "board.options.reset.pulse_ms", "board.credentials.webhook_off_url",
                 "board.custom.set"):
        assert path not in shown, path
    assert f["shown_stop"] and f["shown_dtr"] == [
        "board.options.reset.method", "board.options.reset.pulse_ms",
        "board.options.reset.active", "board.options.reset.settle_s"], f["shown_dtr"]
    assert "board.credentials.webhook_off_url" in f["shown_two"] \
        and "board.credentials.webhook_url" not in f["shown_two"], f["shown_two"]
    assert f["shown_nodefault"] == ["default.profile"], f["shown_nodefault"]
    assert f["custom"] == {"profiles": ["", "cli", "broken"], "shown": 8}, f["custom"]
    # saved after the mapping: only what changed; the board first, then the default
    assert f["unchanged"] == [], f["unchanged"]
    (method, url, body), = f["board_only"]
    assert (method, url) == ("PUT", "/api/mappings/m9/bootloader"), f["board_only"]
    assert body["options"]["prompt"] == "U-Boot> " and body["options"]["char_delay_ms"] == 5
    assert body["options"]["autoboot"]["key"] == "text" and body["type"] == "uboot"
    assert body["rev"] == "r1", body   # (the revision the form was opened at)
    assert body["credentials"] == {"stop_string": "st0p", "login_password": "********",
                                   "webhook_url": "********", "webhook_off_url": "********",
                                   "webhook_on_url": "********", "webhook_header": ""}, body
    assert f["notes_ok"] == [["ok", "Bootloader settings of “Board-9” saved."]]
    assert f["trig"] == ["refreshMappings"], f["trig"]
    assert f["default_only"] == [["PUT", "/api/mappings/m9/bootenv/default", {
        "profile": "lab", "mode": "merge", "values": {"ip": "10.0.0.7"},
        "expect": {"board": "som", "ethaddr": "02:00:00:00:00:09", "serial#": "S1"}}]]
    assert f["params2"] == ["default.values.ip", "default.values.pick"], f["params2"]
    assert f["default_other"] == [["PUT", "/api/mappings/m9/bootenv/default", {
        "profile": "lab2", "mode": "exact", "values": {"ip": "10.0.0.5", "pick": "b"},
        "expect": {"board": "som", "serial#": "S1"}}]], f["default_other"]
    assert f["deleted"] == [["DELETE", "/api/mappings/m9/bootenv/default", None]], f["deleted"]
    # type none: the board's settings kept with it, the default environment left alone
    assert f["none_hidden"] and [c[:2] for c in f["none"]] == [
        ["PUT", "/api/mappings/m9/bootloader"]] and f["none"][0][2]["type"] == "none", f["none"]
    assert f["none"][0][2]["options"]["reset"]["method"] == "webhook"
    # a new mapping: under the id its save named
    assert f["fresh_hidden"] and [c[:2] for c in f["fresh"]] == [
        ["PUT", "/api/mappings/new1/bootloader"]], f["fresh"]
    assert f["fresh"][0][2]["options"]["reset"]["method"] == "dtr"
    assert "rev" not in f["fresh"][0][2], f["fresh"]
    # refused: said, the form again (the board refused: no default sent), the reason at its
    # field, what was typed kept; then the default refused after the board was saved
    ref = f["refused"]
    assert [c[:2] for c in ref["calls"]] == [["PUT", "/api/mappings/m9/bootloader"]], ref["calls"]
    assert ref["notes"] == [["warn", "“Board-9” was applied, but its bootloader settings were not "
                             "saved: board.credentials.webhook_off_url: is needed for this "
                             "webhook reset"]], ref["notes"]
    assert ref["ajax"] == [["GET", "/api/mappings/m9/form", "#form-panel"]], ref["ajax"]
    assert f["again"] == {"mode": "two_step", "ip": "10.0.0.8", "invalid": "true",
                          "at": ["is needed for this webhook reset"],
                          "msg": [False, "Not saved: credentials.webhook_off_url: is needed for "
                                         "this webhook reset"], "dirty": "1"}, f["again"]
    assert f["default_refused"] == {"calls": ["PUT /api/mappings/m9/bootloader",
                                              "PUT /api/mappings/m9/bootenv/default"],
                                    "ajax": 1}, f["default_refused"]
    assert f["default_again"] == {"at": ["must be an IPv4 address"], "ip": "10.0.0.8"}
    # the mapping refused (400, the form shown again): nothing sent, what was typed kept
    assert f["reshown"] == {"prompt": "=>> ", "msg": True, "calls": 0, "dirty": "1"}, f["reshown"]
    # only the Bootloader part changed: the mapping is not sent (no restart), the part is
    # saved, the form closes; "Apply and save as default", a changed field of the mapping,
    # a form the server showed again and a new mapping send the mapping
    only = f["only"]
    assert only["sent"] == "skipped" and [c[:2] for c in only["calls"]] == [
        ["PUT", "/api/mappings/m9/bootloader"]], only
    assert only["calls"][0][2]["options"]["prompt"] == "U-Boot> " and only["calls"][0][2]["rev"] == "r1"
    assert only["closed"] and only["dirty"] is None and only["ajax"] == 0, only
    assert only["notes"] == [["ok", "Bootloader settings of “Board-9” saved."]], only["notes"]
    assert only["trig"] == ["refreshMappings"], only["trig"]
    assert f["sent"] == ["sent"] * 4, f["sent"]
    # ... refused: in place, the reason at its field; changed meanwhile (409): the current
    # revision is taken, and saving again sends it
    ip = f["in_place"]
    assert ip["sent"] == "skipped" and ip["open"] and ip["ajax"] == 0, ip
    assert ip["notes"] == [["warn", "The bootloader settings of “Board-9” were not saved: "
                            "board.options.prompt: is longer than 64 characters"]], ip["notes"]
    assert ip["at"] == ["is longer than 64 characters"] and ip["changed"] == [True, []], ip
    assert ip["again"] == {"calls": [["PUT", "/api/mappings/m9/bootloader", "r2"]],
                           "closed": True, "errors": 0}, ip["again"]
    # another type: the default of the other type is not offered, goes (DELETE) when
    # saved unless one of this type is chosen, and comes back with its type
    rt = f["retype"]
    assert rt["profile"] == "" and rt["offered"] == ["", "cli", "broken"], rt
    assert rt["note"].startswith("The default environment “lab” is a profile for the other"), rt
    assert rt["calls"] == ["PUT /api/mappings/m9/bootloader",
                           "DELETE /api/mappings/m9/bootenv/default"], rt["calls"]
    assert f["retype_back"] == {"profile": "lab", "note": "", "calls": 0}, f["retype_back"]
    # profiles that can't be used: listed, not offered, with why; parameters that are no
    # list: none shown; a default stored for the other type: said
    assert f["listed"] == [["", False, "none"], ["lab", False, "lab"], ["lab2", False, "lab2"],
                           ["broken", True, "broken (can’t be used: bad)"],
                           ["weird", False, "weird"],
                           ["bad2", True, "bad2 (can’t be used: unknown fields: x)"]], f["listed"]
    assert f["weird"] == [], f["weird"]
    assert f["mismatch"]["listed"][1] == "lab (can’t be used: a profile for the other bootloader type)"
    assert f["mismatch"]["note"].startswith("The default environment “lab” can’t be used"), f["mismatch"]
    print("bootloader pages on a DOM stand-in: Settings → Bootloader profiles by role, the "
          "editor without the board's settings, a 3.7 profile kept, the pane's snapshots, "
          "comparisons and jobs; a console's stored data only; the mapping form's Bootloader "
          "part (secrets never shown, what changed saved after the mapping, board first, "
          "refusals at their field, what was typed kept; the part alone when only it "
          "changed; the revision; another type's default; profiles that can't be used)  OK")


def test_no_text_key_twice():
    """A key written twice in a template's dictionary: the later text silently wins."""
    from jinja2 import nodes
    env = make_templates().env
    twice, seen = [], 0
    for name in env.list_templates(extensions=["html"]):
        for d in env.parse(env.loader.get_source(env, name)[0]).find_all(nodes.Dict):
            keys = [i.key.value for i in d.items if isinstance(i.key, nodes.Const)]
            seen += len(keys)
            twice += [f"{name}: {k}" for k in sorted({k for k in keys if keys.count(k) > 1})]
    assert seen > 300 and not twice, (seen, twice)
    print("no key twice in a template's dictionary  OK")


def main():
    test_softbreak()
    test_mappings_table()
    test_durations_translated()
    test_cluster_table()
    test_counters_and_empty_state()
    test_ports_table_and_assets()
    test_htmx_config()
    test_secret_fields()
    test_mapping_form_modbus_fields()
    test_mapping_form_hidden_characters()
    test_mapping_form_mqtt_tls_fields()
    test_mapping_form_requests_disable_themselves()
    test_mapping_form_udp_fields()
    test_number_fields_required()
    test_mapping_form_rfc2217_restore()
    test_mapping_form_port_lock()
    test_mapping_form_kick_hint()
    test_mapping_form_protocols_and_ignored_settings()
    test_mqtt_command_tags()
    test_mqtt_tx_tags()
    test_feedback_area()
    test_select_all_shown()
    test_actions_hold_a_second_click()
    test_polled_controls_keep_their_ids()
    test_panel_openers_scroll_it_into_view()
    test_history_panel_tabs()
    test_keyboard_and_screen_readers()
    test_console_says_why()
    test_unsaved_form_is_guarded()
    test_app_js_inserts_no_server_html()
    test_mapping_form_unit_warnings()
    test_units_not_answering()
    test_mqtt_not_connected()
    test_safe_values_written()
    test_can_tables()
    test_can_header()
    test_can_bus_page()
    test_can_bittiming_buttons()
    test_can_form()
    test_can_recording()
    test_can_js_inserts_no_server_html()
    test_console_commands_panel()
    test_bootenv_pane()
    test_bootenv_dom()
    test_no_text_key_twice()
    print("\nPASS: UI markup contract")


if __name__ == "__main__":
    main()
