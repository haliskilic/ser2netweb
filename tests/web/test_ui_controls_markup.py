"""The markup and the server side of the web UI's controls of 3.10.0 (no browser;
tests/web/test_ui_controls.py drives them in Chromium):

  * the summary strip: rendered with the mappings table and swapped above the panel out of
    band; its counts are the rows' (running, stopped, with a problem, alerts — a row's
    no-data alarm, Modbus units not answering, MQTT down, safe values written —,
    connected clients) and the CAN buses' (running of all, raised alert rules); each count
    a button with a stable id that sets the list's state filter, which offers "With
    clients" and "With alerts"; a row says its clients and its alarm for those filters;
  * a row's More menu: a button (aria-haspopup=menu, aria-expanded, aria-controls) and a
    hidden role=menu list of role=menuitem buttons, Delete last after a separator in the
    danger role; none for a viewer; app.js handles its keys;
  * the mapping form's folded sections: each a <details> under the data-show-when of the
    block it replaced (older cluster peers post the same fields: test_mixed_version_edit
    with the 3.9.0 fixture), with a "N changed" badge; the form carries a new mapping's
    values (forms.form_defaults, the same in every form) and every field of a folded
    section has one; the action bar is sticky only in a window 721 px or wider;
  * a CAN bus's form, laid out the same way (3.11.0): the essentials open, the other
    sections folded with a badge, each field there named by its data-k (what app.js and
    can_pages.can_form_defaults go by) and a new bus's values in every form;
  * Settings → Notifications: the areas list every event exactly once, each with a name;
  * (3.11.0) Settings' index: for each role (and with or without the traffic history, signed
    in or open access) one link per section shown, in page order, each named as its
    section's heading, in groups that are lists named by their heading; the sections are
    not nested; sticky beside them only from 1100 px on, folded ("On this page") below.

Run: python3 tests/web/test_ui_controls_markup.py
"""
import html
import json
import os
import re
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _form_cases as cases
from tests._formsubmit import Form
from tests._server import ROOT
from tests.web.test_mapping_form_roundtrip import render as render_form
from tests.web.test_ui_markup import dashboard, mappings, parse

from jinja2 import ChainableUndefined

from ser2netweb.config import NOTIFY_EVENTS, MappingConfig
from ser2netweb.web.routes import forms
from ser2netweb.web.server import make_templates

CSS = os.path.join(ROOT, "ser2netweb", "web", "static", "app.css")
JS = os.path.join(ROOT, "ser2netweb", "web", "static", "app.js")


def table(statuses, can=None, can_edit=True, boot=None):
    tpl = make_templates().env.get_template("_mappings_body.html")
    return tpl.render(mappings=mappings(), statuses=statuses, can_edit=can_edit, can=can,
                      boot=boot or {})


def test_summary_strip():
    statuses = {
        "m1": {"state": "running", "client_count": 2, "clients": [
            {"peer": "10.0.0.5:5000", "duration": "1m"}, {"peer": "10.0.0.6:5000", "duration": "2m"}],
            "mqtt": {"state": "down", "broker": "b:1883", "error": "refused"}},
        "m3": {"state": "error", "last_error": "no such port"}}
    out = table(statuses, can={"total": 3, "running": 2, "alerts": 1})
    root = parse(out)
    strip = next(n for n in root.walk() if n.attrs.get("id") == "summary")
    assert strip.attrs.get("hx-swap-oob") == "true", strip.attrs
    assert strip.attrs.get("role") == "group" and strip.attrs.get("aria-label"), strip.attrs
    assert out.index('id="summary"') < out.index("<table"), "the strip comes before the table"
    buttons = [n for n in strip.walk() if n.tag == "button"]
    assert [b.attrs["id"] for b in buttons] == [
        "sum-running", "sum-stopped", "sum-problem", "sum-alert", "sum-clients"], buttons
    for b in buttons:
        assert b.attrs.get("data-filter-set") == b.attrs["id"][4:], b.attrs
        assert b.attrs.get("aria-pressed") == "false" and b.attrs.get("type") == "button"
    counts = dict(re.findall(r'id="sum-(\w+)".*?<span class="sum-n">([^<]*)</span>', out))
    # m1 running (2 clients: 1 mapping with clients; MQTT down: an alert), m2 disabled
    # (stopped), m3 error
    assert counts == {"running": "1", "stopped": "1", "problem": "1", "alert": "1",
                      "clients": "1", "can": "2/3"}, counts
    # a row is counted as its filter sees it: a connect-out mapping whose link is down is
    # "with a problem", not running
    down = table({"m2": {"state": "running", "link": "down", "link_error": "refused"}})
    assert dict(re.findall(r'id="sum-(\w+)".*?<span class="sum-n">([^<]*)</span>', down))["running"] == "0"
    can = next(n for n in strip.walk() if n.attrs.get("id") == "sum-can")
    assert can.tag == "a" and can.attrs.get("href") == "/can" and "has" in can.classes(), can.attrs
    assert "1 alert" in out[out.index('id="sum-can"'):out.index("</a>", out.index('id="sum-can"'))]
    rows = {n.attrs["data-mid"]: n for n in root.walk() if n.tag == "tr" and "data-mid" in n.attrs}
    assert rows["m1"].attrs.get("data-alert") == "1" and rows["m1"].attrs["data-clients"] == "2"
    assert "data-alert" not in rows["m2"].attrs and rows["m3"].attrs["data-state"] == "problem"
    # no CAN bus: no CAN count; nothing to count: the counts are 0, not left out
    out = table({}, can={"total": 0, "running": 0, "alerts": 0})
    assert 'id="sum-can"' not in out and '<span class="sum-n">0</span>' in out
    # the dashboard: the strip's place above the panel, the filter's two new states
    page = dashboard()
    assert page.index('id="summary"') < page.index('id="mappings"'), "the strip above the list"
    states = re.findall(r'<option value="(\w*)">', page[page.index("data-filter-state"):
                                                        page.index("</select>", page.index("data-filter-state"))])
    assert states == ["", "running", "stopped", "problem", "clients", "alert"], states
    js = open(JS, encoding="utf-8").read()
    assert '#summary [data-filter-set]' in js and 'st === "clients"' in js and 'st === "alert"' in js
    print("summary strip: counts of the rows and buses, filter buttons with ids, out of band; "
          "'With clients' / 'With alerts'  OK")


def test_row_menu():
    boot = {"m1": {"type": "uboot", "status": "same", "dirty": False}}
    root = parse(table({}, boot=boot))
    for mid, items in (("m1", ["restart", "bootloader", "edit", "copy", "delete"]),
                       ("m2", ["edit", "copy", "delete"])):
        toggle = next(n for n in root.walk() if n.attrs.get("id") == f"m-{mid}-more")
        assert toggle.attrs.get("aria-haspopup") == "menu" and toggle.attrs.get("aria-expanded") == "false"
        assert "data-menu-toggle" in toggle.attrs and toggle.attrs.get("type") == "button"
        assert toggle.attrs.get("aria-describedby") == f"m-{mid}-name", toggle.attrs
        menu = next(n for n in root.walk() if n.attrs.get("id") == toggle.attrs["aria-controls"])
        assert menu.attrs.get("role") == "menu" and "hidden" in menu.attrs, menu.attrs
        assert menu.attrs.get("aria-labelledby") == toggle.attrs["id"], menu.attrs
        kids = [n for n in menu.children]
        got = [n.attrs["id"][len(f"m-{mid}-"):] for n in kids if n.tag == "button"]
        assert got == items, (mid, got)
        for b in (n for n in kids if n.tag == "button"):
            assert b.attrs.get("role") == "menuitem" and b.attrs.get("tabindex") == "-1", b.attrs
            assert b.attrs.get("aria-describedby", "").endswith(f"m-{mid}-name"), b.attrs
        assert kids[-2].attrs.get("role") == "separator" and "danger" in kids[-1].classes(), \
            [n.attrs for n in kids[-2:]]
    viewer = table({}, can_edit=False)
    assert "data-menu" not in viewer and "-more" not in viewer, "a viewer has no menu"
    js = open(JS, encoding="utf-8").read()
    for key in ('"Escape"', '"ArrowDown"', '"ArrowUp"', '"Home"', '"End"', '"Tab"'):
        assert key in js[js.index("A row's \"More ▾\" menu"):], key
    print("row menu: a button and a role=menu list, items in order, Delete apart in the "
          "danger role, none for a viewer  OK")


# each folded section and the data-show-when of the block it replaced (None: none)
SECTIONS = {"mf-serial": None, "mf-access": "kind=net", "mf-connect": "kind=net",
            "mf-udp": "kind=net", "mf-tls": "kind=net", "mf-upkeep": None, "mf-data": None,
            "mf-alarms": None, "mf-trace": None, "mf-mqtt": "kind=net",
            "mf-modbus": "network_protocol=modbus"}


def counted(form, sec):
    return {e.attrs["name"] for e in sec.walk()
            if e.tag in ("input", "select", "textarea") and e.attrs.get("name")
            and e.attrs.get("type") not in ("hidden", "file", "password")
            and not re.match(r"opt_cr\d+_", e.attrs["name"])}


def test_form_sections():
    new = render_form(MappingConfig(name=""))   # (rendered as the routes do)
    form = Form(new)
    secs = {e.attrs["id"]: e for e in form.form.walk() if e.tag == "details" and "fsec" in
            (e.attrs.get("class") or "").split()}
    assert set(secs) == set(SECTIONS), sorted(secs)
    for sid, cond in SECTIONS.items():
        assert secs[sid].attrs.get("data-show-when") == cond, (sid, secs[sid].attrs)
        assert "open" not in secs[sid].attrs, f"{sid} is folded"
        summary = next(e for e in secs[sid].children if getattr(e, "tag", "") == "summary")
        assert any("data-changed" in e.attrs and "hidden" in e.attrs for e in summary.walk()), sid
    defaults = json.loads(html.unescape(form.form.attrs["data-defaults"]))
    assert defaults == forms.form_defaults(), "the form carries forms.form_defaults()"
    missing = sorted(set().union(*(counted(form, s) for s in secs.values())) - defaults.keys())
    assert not missing, f"fields of a folded section without a default: {missing}"
    # the values a browser starts the new form with, field by field of the folded sections
    # (the device and the bind address offered, essentials, depend on the machine)
    folded = set().union(*(counted(form, s) for s in secs.values()))
    for e in form._all("input", "select", "textarea"):
        name, kind = e.attrs.get("name"), e.attrs.get("type", "text")
        if name not in folded:
            continue
        want = ("1" if "checked" in e.attrs else "") if kind in ("checkbox", "radio") else form.value(e)
        if e.tag != "input" or kind in ("checkbox", "radio") or form.value(e) == e.attrs.get("value", ""):
            assert defaults[name] == want, (name, defaults[name], want)
    for name, value in (("network_max_connections", "1"), ("network_kick_old_user", ""),
                        ("serial_baudrate", "9600"), ("mqtt_protocol", "3.1.1"),
                        ("opt_console_encoding", "utf-8"), ("modbus_points", "")):
        assert defaults[name] == value, (name, defaults[name])
    # an edited mapping's form: the same defaults (a new mapping's, not its own values)
    m = MappingConfig.from_dict(cases.mappings()[0])
    edit = Form(render_form(m))
    assert json.loads(html.unescape(edit.form.attrs["data-defaults"])) == defaults
    # the action bar: in view at the bottom of the window only from 721 px on
    css = open(CSS, encoding="utf-8").read()
    sticky = [m.start() for m in re.finditer(r"\.form-bar\s*\{[^}]*position:\s*sticky", css)]
    media = css.rfind("@media", 0, sticky[0]) if sticky else -1
    assert len(sticky) == 1 and css[media:media + 40].startswith("@media (min-width: 721px)"), \
        css[media:media + 40]
    print(f"mapping form: {len(SECTIONS)} folded sections under their old conditions, with a "
          "badge; a new mapping's values in every form; sticky bar from 721 px  OK")


# (3.11.0) the CAN bus form's folded sections, in order, and the data-show-when of each
CAN_SECTIONS = {"cf-tx": None, "cf-services": None, "cf-lend": "adapter.backend=socketcan,auto",
                "cf-signals": None, "cf-alerts": None, "cf-mqtt": None, "cf-record": None}


def test_can_form_sections():
    from tests.web.test_ui_markup import can_buses, can_page

    from ser2netweb.can.config import CanBusConfig
    from ser2netweb.web.routes.can_pages import can_form_defaults, form_context, modes_offered
    defaults = can_form_defaults()
    for is_new, bus in ((True, CanBusConfig()), (False, can_buses()[0])):
        page = can_page("can_form.html", can_operate=True, is_admin=True,
                        **{**form_context(bus, is_new, modes_offered({}, bus)), "auto_is": "socketcan"})
        form = Form(page[page.index('<form class="mform can-form"'):])   # (not the shell's)
        assert form.form.attrs.get("id") == "can-form", form.form.attrs
        assert "data-sections" in form.form.attrs, form.form.attrs
        assert json.loads(html.unescape(form.form.attrs["data-defaults"])) == defaults, \
            "the form carries can_pages.can_form_defaults()"
        index = [e for e in form.form.walk() if "data-form-index" in e.attrs]
        assert len(index) == 1 and index[0].tag == "nav" and index[0].attrs.get("aria-label"), index
        secs = [e for e in form.form.walk() if "fsec" in (e.attrs.get("class") or "").split()]
        assert [(e.tag, e.attrs.get("id")) for e in secs] == \
            [("section", "cf-basics")] + [("details", sid) for sid in CAN_SECTIONS], secs
        assert all(e.attrs.get("data-index-title") for e in secs), "each section has its index title"
        basics, folded = secs[0], dict(zip(CAN_SECTIONS, secs[1:]))
        # the essentials: name, Enabled, the adapter, the bit timing (its advanced part a
        # sub-fold, as before) and the listen-only / take-part choice
        keys = {e.attrs["data-k"] for e in basics.walk() if "data-k" in e.attrs}
        assert {"name", "enabled", "adapter.backend", "bus.bitrate", "bus.tdc_mode",
                "bus.listen_only"} <= keys, sorted(keys)
        tdc = next(e for e in basics.walk() if e.attrs.get("data-k") == "bus.tdc_mode")
        assert tdc.closest("details") is not None and tdc.closest("details") is not basics
        for sid, cond in CAN_SECTIONS.items():
            sec = folded[sid]
            assert sec.attrs.get("data-show-when") == cond, (sid, sec.attrs)
            assert "open" not in sec.attrs, f"{sid} is folded"
            summary = next(e for e in sec.children if getattr(e, "tag", "") == "summary")
            assert any("data-changed" in e.attrs and "hidden" in e.attrs for e in summary.walk()), sid
            # every field it counts (by name) is one can.js sends (its name is its data-k)
            # and has a default
            for e in sec.walk():
                if e.tag in ("input", "select", "textarea") and ("data-k" in e.attrs or "name" in e.attrs):
                    assert e.attrs.get("name") == e.attrs.get("data-k"), e.attrs
                    if e.attrs.get("type") not in ("hidden", "file", "password"):
                        assert e.attrs["name"] in defaults, f"{sid}: {e.attrs['name']} has no default"
        if is_new:
            # the values a browser starts a new bus's form with, field by field of the
            # folded sections (a second parser: tests/_formsubmit.py)
            for e in form._all("input", "select", "textarea"):
                k, kind = e.attrs.get("data-k"), e.attrs.get("type", "text")
                if not k or kind in ("hidden", "file", "password") or not any(
                        e in sec.walk() for sec in folded.values()):
                    continue
                want = ("1" if "checked" in e.attrs else "") if kind == "checkbox" else form.value(e)
                assert defaults[k] == want, (k, defaults[k], want)
    for key, value in (("tx.enabled", ""), ("tx.max_age_ms", "2000"), ("tx.burst_ms", "8"),
                       ("mqtt.protocol", "3.1.1"),
                       ("services.cannelloni.udp", "1"), ("lend.require_lease", "1"),
                       ("notes", ""), ("bus.listen_only", ""), ("adapter.backend", "auto")):
        assert defaults[key] == value, (key, defaults[key])
    assert "mqtt.password" not in defaults, "a password is never counted"
    # one head for the folded sections of both forms
    env = make_templates().env
    for name in ("_mapping_form.html", "can_form.html"):
        source = env.loader.get_source(env, name)[0]
        assert "import" in source and "fsec_head" in source and "{% macro fsec_head" not in source, name
    print(f"CAN bus form: essentials open, {len(CAN_SECTIONS)} folded sections with a badge, "
          "each field there named by its data-k, a new bus's values in every form  OK")


def test_notification_areas():
    env = make_templates().env
    source = env.loader.get_source(env, "settings.html")[0]
    block = source[source.index("{% set event_groups = ["):]
    block = block[:block.index("] %}") + 4]
    areas = re.findall(r'\(_\("([^"]+)"\), \[([^\]]*)\]\)', block)
    events = [e for _name, members in areas for e in re.findall(r"'(\w+)'", members)]
    assert len(events) == len(set(events)), sorted(e for e in events if events.count(e) > 1)
    assert set(events) == set(NOTIFY_EVENTS), (set(NOTIFY_EVENTS) ^ set(events))
    labels = source[source.index("{% set event_labels = {"):source.index("{% set event_hints")]
    assert set(re.findall(r"'(\w+)': _\(", labels)) == set(NOTIFY_EVENTS), "an event without a name"
    loop = source[source.index("{% for gname, gevents in event_groups %}"):]
    loop = loop[:loop.index("{% endfor %}\n      <div class=\"ev-tail\">")]
    for part in ("data-ev-group", "data-ev-all", 'name="notify_event_{{ e }}"', 'role="group"',
                 "aria-labelledby"):
        assert part in loop, part
    assert 'name="' not in loop.split("data-ev-all")[1].split(">")[0], "the All box is not posted"
    print(f"notifications: {len(areas)} areas list the {len(NOTIFY_EVENTS)} events once each, "
          "each with a name; an All box per area (not posted)  OK")


class Unset(ChainableUndefined):
    """What a test doesn't give a page: empty, false, 0 (the rest of it still renders)."""
    __slots__ = ()

    def __lt__(self, other):
        return False
    __le__ = __gt__ = __ge__ = __lt__

    def __call__(self, *args, **kwargs):
        return self

    def __getitem__(self, key):
        return self

    def __int__(self):
        return 0

    def __float__(self):
        return 0.0

    def __add__(self, other):
        return self
    __radd__ = __sub__ = __rsub__ = __mul__ = __truediv__ = __floordiv__ = __mod__ = __add__


def settings_main(role, history=True, anonymous=False):
    """Settings' <main> for a signed-in user with `role` (or open access without an account,
    with that role); `history`: the traffic history's part (routes/settings.py gives it to
    admins). What else the route gives the sections reads as empty here."""
    tpl = make_templates().env.overlay(undefined=Unset).get_template("settings.html")
    request = types.SimpleNamespace(state=types.SimpleNamespace(csrf_token="t", lang="en", user=None))
    me = types.SimpleNamespace(role=role, source="anonymous" if anonymous else "local",
                               username="" if anonymous else "u", totp_on=False)
    view = {"totals": {}, "lines": [], "deleted": []} if history else None
    ctx = tpl.new_context({"request": request, "me": me, "base": "", "personal_tokens": ([], []),
                           "history_view": view})
    return "".join(tpl.blocks["main"](ctx))


SETTINGS_ADMIN = ["account", "access-tokens", "admin-interface", "access", "audit-log", "retention",
                  "traffic-history", "users", "ldap", "oidc", "cluster-settings", "notifications",
                  "syslog", "updates", "tls", "reverse-proxy", "api-token", "ai-assistants", "pools", "import",
                  "bootloader-profiles", "change-history", "backups"]


def test_settings_index():
    viewer = ["account", "access-tokens", "admin-interface", "change-history"]
    operator = viewer[:3] + ["pools", "import", "bootloader-profiles", "change-history"]
    no_history = [s for s in SETTINGS_ADMIN if s != "traffic-history"]
    cases = [("viewer", True, False, viewer), ("viewer", False, False, viewer),
             ("operator", True, False, operator), ("operator", False, False, operator),
             ("admin", True, False, SETTINGS_ADMIN), ("admin", False, False, no_history),
             # open access: no account, so no access tokens
             ("viewer", False, True, [s for s in viewer if s != "access-tokens"]),
             ("admin", True, True, [s for s in SETTINGS_ADMIN if s != "access-tokens"])]
    for role, history, anonymous, want in cases:
        where = f"{role}{' open access' if anonymous else ''}{'' if history else ', no history'}"
        page = settings_main(role, history, anonymous)
        root = parse(page)
        sections = [n for n in root.walk() if n.tag == "section"]
        assert [n.attrs.get("id") for n in sections] == want, (where, [n.attrs.get("id") for n in sections])
        assert all("panel" in n.classes() and not any(a.tag == "section" for a in n.ancestors())
                   for n in sections), f"{where}: a section inside another (or not a panel)"
        navs = [n for n in root.walk() if "data-settings-index" in n.attrs]
        assert len(navs) == 1 and navs[0].tag == "nav" and navs[0].attrs.get("aria-label"), where
        nav = navs[0]
        assert not any(a.tag == "section" for a in nav.ancestors()), f"{where}: the index in a section"
        links = [a.attrs.get("href") for a in nav.walk() if a.tag == "a"]
        assert links == ["#" + s for s in want], (where, links)
        # (it comes before the sections: first in a narrow window, the left column in a wide one)
        assert page.index("data-settings-index") < page.index("<section"), where
        summary = [n for n in nav.walk() if n.tag == "summary"]
        assert len(summary) == 1 and summary[0].parent.tag == "details" and \
            "open" not in summary[0].parent.attrs, f"{where}: the index is folded (app.js opens it)"
        ids = {n.attrs.get("id") for n in nav.walk()}
        lists = [n for n in nav.walk() if n.tag == "ul"]
        assert lists and all(ul.attrs.get("aria-labelledby") in ids and
                             any(c.tag == "li" for c in ul.children) for ul in lists), \
            f"{where}: a group without a name or without links"
        for sid in want:
            head = re.search(rf'<section class="panel panel-narrow" id="{sid}".*?<h2>([^<]*)<', page, re.S)
            text = re.search(rf'<a href="#{sid}">([^<]*)</a>', page)
            assert head and text and text.group(1) == head.group(1).strip(), \
                (where, sid, text and text.group(1))
    assert "Signed out (open access)" in settings_main("admin", anonymous=True).split("</nav>")[0]
    # sticky beside the sections from 1100 px on (its summary hidden), folded above them below
    css = open(CSS, encoding="utf-8").read()
    wide = css[css.index("@media (min-width: 1100px) {\n  .settings-layout"):]
    wide = wide[:wide.index("\n}\n")]
    assert "position: sticky" in wide and ".settings-toc > summary { display: none; }" in wide, wide
    rest = css.replace(wide, "")
    assert not re.search(r"\.settings-index\s*\{[^}]*position:\s*sticky", rest), "sticky below 1100 px"
    js = open(JS, encoding="utf-8").read()
    for part in ("[data-settings-index]", '"(min-width: 1100px)"', "IntersectionObserver",
                 'setAttribute("aria-current", "true")', 'setAttribute("tabindex", "-1")'):
        assert part in js, part
    print(f"settings index: one link per section shown, in page order, named as its heading, "
          f"for {len(cases)} kinds of users; sticky only from 1100 px  OK")


def main():
    test_summary_strip()
    test_row_menu()
    test_form_sections()
    test_can_form_sections()
    test_notification_areas()
    test_settings_index()
    print("\nPASS: the markup of the summary strip, row menu, form sections, notification areas, "
          "settings index")


if __name__ == "__main__":
    main()
