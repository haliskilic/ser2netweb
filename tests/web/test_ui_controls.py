"""The web UI's controls of 3.10.0 in a real browser (Playwright + Chromium, opt-in like
tests/web/test_ui_layout.py):

  * a mapping row's More menu (a button and a role=menu list): Enter opens it on its first
    item, ↓ ↑ Home End move (round), Escape closes it and gives the focus back to More, ↓ on
    More opens it too, Tab closes it; Edit chosen from it opens the form, and Cancel gives
    the focus back to More;
  * the summary strip over the list: its counts are the rows' (running, stopped, with a
    problem, alerts, connected clients — the last three need socat — and the CAN buses
    running); a count is a toggle of the list's state filter (pressed while it is the
    filter; again: all states), and the filter's "With clients" / "With alerts" show the
    rows with a client / an alarm;
  * the mapping form: a folded section says how many of its settings differ from a new
    mapping's (the defaults the server gives the form), the section index the same, both
    following what is typed; a section that doesn't apply is left out (UDP for a TCP
    server, connecting out for a server); a field the browser refuses at a submit opens the
    folded section it is in; the action bar stays at the bottom of the window from 721 px
    on, not on a phone;
  * a CAN bus's form (3.11.0), the same way: nothing counted for a new bus; an existing
    one's sections count what differs from a new bus's (two fields typed, a rule added to
    a list), so does the index, whose links open their section; Lending is left out for
    the simulated bus; a field refused at a submit opens its folded section and nothing is
    sent; the bar is sticky from 721 px on, Delete last and apart; Tab to the last field
    before the bar (Notes) at 1280 and 721 px shows it above the bar, not under it (WCAG
    2.4.11); on a phone (390 px, English and Turkish) a section's title wraps beside its
    badge instead of running over it, and nothing scrolls sideways;
  * Settings → Notifications: an area's All box ticks and unticks its events, and is half
    ticked while only some are;
  * (3.11.0) Settings' index: a link per section in page order (an admin's, a viewer's); from
    1100 px open beside the sections and in view while the page scrolls, its last link
    reachable at the top of the page and the wheel over it scrolling the page at its end; a
    link (clicked or by the keyboard) scrolls to its section, focuses its heading, marks
    itself and puts the section in the address; a short section, or one near the end, stays
    marked after a click or a /settings#section address until the user scrolls, the page
    moves 60 % of the window or the focus goes into another section; the mark follows the
    scrolling, to the last section at the end, where the whole index fits; folded above
    the sections at 390 px and when the window is made narrower (open again when wider); no
    layout width scrolls sideways;
  * a CAN signal's plot (a DBC database, the rest-bus simulation): a crosshair and a readout of the value and its
    time follow the pointer and the keyboard (← → Home End, Escape hides it), and the plot
    is drawn again in the other theme's colours;
  * an action whose answer comes after the table was replaced (its 2-second refresh: the
    row and the button that asked are gone) still says what it did;
  * (#292) a click on a row's button 0 or 5 ms after the table's refresh brought it reaches
    the server (htmx wired swapped-in buttons only when it settled the swap, 20 ms later
    by default, and a click before then did nothing);
  * (3.11.0) a CAN bus's row on /can and a peer's row in the dashboard's LAN cluster panel
    (a second node, a manual peer): their More menus by the keyboard as a mapping row's
    (Enter on the first item, ↓ ↑ Home End round, Escape gives the focus back to More);
    while one is open its table's own refresh (2 s, 5 s) is held back, and once it is
    closed the table is refreshed; a CAN bus's Restart chosen from it acts (can.js) and the
    refreshed table gives the focus to the row's More; its Edit, a link, goes to the bus's
    form with Space too; a peer's Edit opens the peer's form, whose Cancel gives the focus
    back to the row's More;
  * (3.11.0, #277) the serial + CAN timeline's list of cards, drawn again whenever its
    counts change: a press on a card's button across a redraw acts when released (the card
    is kept while the pointer is pressed, or while Space is held on the button: Space
    clicks on its release), and the focus on a card's button stays on it (the same id)
    once the card is drawn again, so Enter acts;
  * the Fleet updates page's Approve, Install and Roll out ask their question first: nothing
    is sent when it is dismissed, the nodes ticked and the action when it is accepted, and
    every button of the form is off while the request runs;
  * a mapping's History download with another format chosen: no question about unsaved
    changes, neither for the download nor at Close; one event / one session found is
    said in the singular;
  * phone cards (390 px): a label of two lines makes its cell as high as itself, and the
    value stays beside it;
  * (3.11.0) the rows of what was deleted live (a mapping, a CAN bus, a peer's mapping) keep
    their two buttons on one line from 1100 px, in English and Turkish, the page not
    scrolling sideways (test_ui_layout.py's ROW_LINES_JS and CHECK_JS).

Opt-in: needs `pip install playwright && python -m playwright install chromium`. Skipped
when Playwright or its browser is missing, unless SER2NETWEB_UI_TESTS=1 (the CI 'ui' job).

Run: python3 tests/web/test_ui_controls.py
"""
import json
import os
import shutil
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC
from tests._server import Server, free_port, free_udp_port
from tests.web.test_ui_layout import CHECK_JS, ROW_LINES_JS

from ser2netweb import envvars
from ser2netweb.web.auth import hash_password, hash_token

REQUIRED = envvars.get("SER2NETWEB_UI_TESTS") == "1"
PASSWORD = "controls-pass-1"
ALPHA, BETA, GAMMA = "uictlalpha01", "uictlbeta001", "uictlgamma01"
BUS, PEER = "uictlcanbus1", "uictlcanbus2"
REMOTE = "uictlremote1"   # the mapping of the second node (a LAN cluster peer)
KEY = "ui-controls-cluster-key"
TOKEN = "ui-controls-peer-admin-token-0123456789"   # the peer's REST API, as an admin


def skip(why):
    if REQUIRED:
        raise AssertionError(f"SER2NETWEB_UI_TESTS=1 but {why}")
    print(f"SKIP browser controls test: {why} "
          "(pip install playwright && python -m playwright install chromium)")


def config(beta_port: str, peer_port: int) -> dict:
    """alpha: enabled, its device missing (a problem), with two settings of "Clients and
    access" changed; beta: on a socat PTY when there is socat (running, a client, a 10 s
    no-data alarm), else disabled; gamma: disabled; two CAN buses on the simulated adapter;
    the LAN cluster with the node on 127.0.0.1:`peer_port` as a manual peer."""
    def net(**more):
        return dict({"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": free_port()}, **more)
    return {
        "users": [{"username": "admin", "password_hash": hash_password(PASSWORD),
                   "role": "admin", "pwd_version": 1},
                  {"username": "viewer", "password_hash": hash_password(PASSWORD),
                   "role": "viewer", "pwd_version": 1}],
        "mappings": [
            {"id": ALPHA, "name": "alpha", "enabled": True,
             "serial": {"port": "/dev/ser2net-ui-controls-missing"},
             "network": net(max_connections=3, kick_old_user=True)},
            {"id": BETA, "name": "beta", "enabled": bool(beta_port),
             "serial": {"port": beta_port or "/dev/ser2net-ui-controls-beta"},
             "network": net(), "options": {"no_data_alarm_s": 10}},
            {"id": GAMMA, "name": "gamma", "enabled": False,
             "serial": {"port": "/dev/ser2net-ui-controls-gamma"}, "network": net()},
        ],
        # (two on one simulated bus: the second acknowledges the first one's frames)
        "can_buses": [{"id": bid, "name": name, "adapter": {"backend": "sim",
                                                          "channel": "ui-controls"},
                       "bus": {"bitrate": 125000, "listen_only": False},
                       "tx": {"enabled": True}} for bid, name in ((BUS, "bench"), (PEER, "peer"))],
        "cluster": {"enabled": True, "key": KEY, "discovery_port": free_udp_port(),
                    "peers": [f"127.0.0.1:{peer_port}"]},
    }


def peer_config() -> dict:
    """The second node: a LAN cluster peer with one enabled mapping (its device missing)."""
    return {"users": [{"username": "admin", "password_hash": hash_password(PASSWORD),
                       "role": "admin", "pwd_version": 1}],
            "api_tokens": [{"id": "00000000000000e3", "name": "admin", "sha256": hash_token(TOKEN),
                            "role": "admin", "created": time.time(), "expires": 0}],
            "cluster": {"enabled": True, "key": KEY, "discovery_port": free_udp_port(),
                        "advertise_ip": "127.0.0.1"},
            "mappings": [{"id": REMOTE, "name": "remote", "enabled": True,
                          "serial": {"port": "/dev/ser2net-ui-controls-remote"},
                          "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                                      "port": free_port()}}]}


def until(page, js, ms=15000, arg=None):
    try:
        page.wait_for_function(js, arg=arg, timeout=ms)
        return True
    except Exception:
        return False


def present(page, sel, ms=10000):
    """`sel` is on the page (waited for up to `ms`): False instead of Playwright's 30 s
    timeout and traceback, so that a check says what is missing and the next ones run."""
    try:
        page.wait_for_selector(sel, state="attached", timeout=ms)
        return True
    except Exception:
        return False


def wired(page, eid, ms=5000):
    """htmx has wired the control `eid`: a refresh's swapped-in rows are wired when htmx
    settles the swap, and a click on one of their buttons before then does nothing. Since
    #292 it settles at once (base.html: defaultSettleDelay 0; before, a timer 20 ms after
    the swap); the check stays, so that a test's keys never outrun it."""
    return until(page, "id => { const e = document.getElementById(id);"
                       " return !!e && !e.closest('.htmx-added, .htmx-settling'); }", ms, eid)


def active(page):
    return page.evaluate("() => document.activeElement && document.activeElement.id")


def shown_rows(page):
    return page.evaluate("() => [...document.querySelectorAll('#mappings tr[data-mid]')]"
                         ".filter(r => !r.hidden).map(r => r.dataset.name)")


def count(page, key):
    return page.evaluate("k => +document.querySelector('#sum-' + k + ' .sum-n').textContent", key)


def check_menu(page, bad):
    menu, toggle = f"#m-{ALPHA}-menu", f"#m-{ALPHA}-more"
    page.focus(toggle)
    page.keyboard.press("Enter")
    if not page.is_visible(menu) or active(page) != f"m-{ALPHA}-restart":
        bad.append(f"menu: Enter does not open it on its first item ({active(page)})")
    if page.get_attribute(toggle, "aria-expanded") != "true":
        bad.append("menu: More does not say it is open (aria-expanded)")
    for key, want in (("ArrowDown", "edit"), ("ArrowDown", "copy"), ("End", "delete"),
                      ("ArrowDown", "restart"), ("ArrowUp", "delete"), ("Home", "restart")):
        page.keyboard.press(key)
        if active(page) != f"m-{ALPHA}-{want}":
            bad.append(f"menu: {key} goes to {active(page)}, not {want}")
    page.keyboard.press("Escape")
    if page.is_visible(menu) or active(page) != f"m-{ALPHA}-more":
        bad.append(f"menu: Escape does not close it and give the focus back ({active(page)})")
    if page.get_attribute(toggle, "aria-expanded") != "false":
        bad.append("menu: closed, More still says open")
    page.keyboard.press("ArrowDown")
    if not page.is_visible(menu) or active(page) != f"m-{ALPHA}-restart":
        bad.append("menu: ↓ on More does not open it on its first item")
    page.keyboard.press("Tab")
    if page.is_visible(menu):
        bad.append("menu: Tab does not close it")
    # an item chosen: its panel opens and the menu closes; Cancel gives the focus to More
    page.focus(toggle)
    page.keyboard.press("Enter")
    page.keyboard.press("ArrowDown")       # Edit
    if not wired(page, f"m-{ALPHA}-edit"):
        bad.append("menu: Edit is not wired by htmx 5 s after the table's refresh")
    page.keyboard.press("Enter")
    page.wait_for_selector("#form-panel form[data-sections]")
    if page.is_visible(menu):
        bad.append("menu: still open after Edit was chosen")
    page.click("#form-panel #form-cancel")
    if not until(page, "id => document.activeElement && document.activeElement.id === id",
                 5000, f"m-{ALPHA}-more"):
        bad.append(f"menu: Cancel gives the focus to {active(page)}, not to the row's More")


def check_summary(page, bad, socat):
    want = {"problem": 1, "stopped": 1 if socat else 2, "running": 1 if socat else 0}
    if socat:
        want.update(clients=1, alert=1)
    for key, n in want.items():
        if count(page, key) != n:
            bad.append(f"summary: {key} {count(page, key)}, not {n}")
    can = page.text_content("#sum-can .sum-n")
    if can != "2/2":
        bad.append(f"summary: CAN buses running {can!r}, not '2/2'")
    if page.get_attribute("#sum-can", "href") is None:
        bad.append("summary: the CAN buses' count is no link")
    page.click("#sum-problem")
    if shown_rows(page) != ["alpha"] or page.get_attribute("#sum-problem", "aria-pressed") != "true" \
            or page.input_value("[data-filter-state]") != "problem":
        bad.append(f"summary: 'with a problem' shows {shown_rows(page)}")
    page.click("#sum-problem")
    if len(shown_rows(page)) != 3 or page.get_attribute("#sum-problem", "aria-pressed") != "false":
        bad.append(f"summary: a second click does not show all ({shown_rows(page)})")
    page.click("#sum-stopped")
    if "alpha" in shown_rows(page) or "gamma" not in shown_rows(page):
        bad.append(f"summary: 'stopped' shows {shown_rows(page)}")
    if socat:
        for state, rows in (("clients", ["beta"]), ("alert", ["beta"])):
            page.select_option("[data-filter-state]", state)
            if shown_rows(page) != rows:
                bad.append(f"filter {state}: {shown_rows(page)}, not {rows}")
            if page.get_attribute(f"#sum-{state}", "aria-pressed") != "true":
                bad.append(f"filter {state}: its count is not shown pressed")
    page.select_option("[data-filter-state]", "")


def badge(page, sec):
    return page.evaluate("s => { const b = document.querySelector('#' + s + ' > summary [data-changed]');"
                         " return b && !b.hidden ? b.textContent : ''; }", sec)


def check_form(page, bad):
    # a new mapping: nothing differs from a new mapping's
    page.click("#add-mapping")
    page.wait_for_selector("#form-panel form[data-sections]")
    page.wait_for_timeout(300)
    found = page.evaluate("() => [...document.querySelectorAll('#form-panel [data-changed]')]"
                          ".filter(b => !b.hidden).map(b => b.textContent)")
    if found:
        bad.append(f"form: a new mapping's sections say {found}")
    page.click("#form-panel #form-cancel")
    # alpha: two settings of "Clients and access" changed
    page.click(f"#m-{ALPHA}-more")
    page.click(f"#m-{ALPHA}-edit")
    page.wait_for_selector("#form-panel form[data-sections]")
    page.wait_for_timeout(300)
    if badge(page, "mf-access") != "2 changed":
        bad.append(f"form: 'Clients and access' says {badge(page, 'mf-access')!r}, not '2 changed'")
    link = page.text_content("[data-form-index] a[href='#mf-access'] [data-changed]")
    if link != "2":
        bad.append(f"form: the index says {link!r} for 'Clients and access'")
    page.click("#mf-upkeep > summary")
    page.fill("#form-panel input[name=opt_idle_timeout_s]", "77")
    if not until(page, "() => { const b = document.querySelector('#mf-upkeep > summary [data-changed]');"
                       " return b && !b.hidden && b.textContent === '1 changed'; }", 3000):
        bad.append(f"form: typing does not count ({badge(page, 'mf-upkeep')!r})")
    hidden = page.evaluate("() => ['mf-udp', 'mf-connect'].filter(id => "
                           "getComputedStyle(document.getElementById(id)).display === 'none')")
    if hidden != ["mf-udp", "mf-connect"]:
        bad.append(f"form: sections that don't apply to a TCP server shown: {hidden}")
    page.select_option("#form-panel select[name=network_mode]", "udp")
    page.wait_for_timeout(200)
    if not page.is_visible("#mf-udp > summary") or page.is_visible("#mf-connect > summary"):
        bad.append("form: UDP mode does not show the UDP section alone")
    page.select_option("#form-panel select[name=network_mode]", "server")
    # a refused field in a folded section: the browser opens it to show the field
    page.fill("#form-panel input[name=opt_idle_timeout_s]", "")
    page.evaluate("() => document.getElementById('mf-upkeep').open = false")
    page.click("#form-panel button.primary[type=submit]")
    if not until(page, "() => document.getElementById('mf-upkeep').open", 3000):
        bad.append("form: a required field left empty in a folded section does not open it")
    # the action bar: in view at the bottom of the window (sticky) from 721 px on
    for width, want in ((1280, "sticky"), (721, "sticky"), (720, "static"), (390, "static")):
        page.set_viewport_size({"width": width, "height": 800})
        pos = page.evaluate("() => getComputedStyle(document.querySelector('#form-panel .form-bar')).position")
        if pos != want:
            bad.append(f"form: the action bar is {pos} at {width} px, not {want}")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.evaluate("() => { const f = document.querySelector('#form-panel form'); f.removeAttribute('data-dirty'); }")
    page.once("dialog", lambda d: d.accept())
    page.click("#form-panel #form-cancel")


def check_can_form(page, base, bad):
    def badge_is(sec, text):
        return until(page, "([s, t]) => { const b = document.querySelector('#' + s + ' > summary [data-changed]');"
                           " return b && !b.hidden && b.textContent === t; }", 3000, [sec, text])
    page.goto(f"{base}/can/new")
    page.wait_for_selector("#can-form[data-sections] [data-form-index] a")
    page.wait_for_timeout(300)
    found = page.evaluate("() => [...document.querySelectorAll('#can-form [data-changed]')]"
                          ".filter(b => !b.hidden).map(b => b.textContent)")
    if found:
        bad.append(f"CAN form: a new bus's sections say {found}")
    page.goto(f"{base}/can/{BUS}/edit")
    page.wait_for_selector("#can-form [data-form-index] a")
    # its transmission is on: one setting of Transmission differs from a new bus's
    if not badge_is("cf-tx", "1 changed"):
        bad.append(f"CAN form: Transmission says {badge(page, 'cf-tx')!r}, not '1 changed'")
    if page.text_content("[data-form-index] a[href='#cf-tx'] [data-changed]") != "1":
        bad.append("CAN form: the index does not count Transmission's change")
    if page.is_visible("#cf-lend > summary") or page.is_visible("[data-form-index] a[href='#cf-lend']"):
        bad.append("CAN form: Lending is shown for a simulated bus")
    # an index link opens its section, marks itself and moves the focus to the section
    page.click("[data-form-index] a[href='#cf-mqtt']")
    if not page.evaluate("() => document.getElementById('cf-mqtt').open"):
        bad.append("CAN form: the index link does not open MQTT")
    if page.get_attribute("[data-form-index] a[href='#cf-mqtt']", "aria-current") != "true":
        bad.append("CAN form: the followed index link is not marked current")
    if not page.evaluate("() => document.activeElement === document.querySelector('#cf-mqtt > summary')"):
        bad.append(f"CAN form: the focus is on {active(page)!r}, not MQTT's head")
    # two settings of a folded section changed; a rule added to a list counts once
    page.check("#can-form input[name='mqtt.enabled']")
    page.fill("#can-form input[name='mqtt.host']", "broker.example")
    if not badge_is("cf-mqtt", "2 changed"):
        bad.append(f"CAN form: MQTT says {badge(page, 'cf-mqtt')!r} after two changes")
    if page.text_content("[data-form-index] a[href='#cf-mqtt'] [data-changed]") != "2":
        bad.append("CAN form: the index does not follow MQTT's changes")
    page.click("#cf-alerts > summary")
    page.click("#cf-alerts [data-row-add]")
    if not badge_is("cf-alerts", "1 changed"):
        bad.append(f"CAN form: an added alert rule counts {badge(page, 'cf-alerts')!r}")
    # a required field left empty in a closed section: the browser opens it, nothing is sent
    sent = []

    def asked(r):
        if r.method in ("POST", "PATCH") and "/api/can/buses" in r.url:
            sent.append(r.url)
    page.on("request", asked)
    page.evaluate("() => { const f = document.querySelector(\"#can-form input[name='tx.max_age_ms']\");"
                  " f.value = ''; f.closest('details.sub-fold').open = false;"
                  " document.getElementById('cf-tx').open = false; }")
    page.click("#can-form-save")
    if not until(page, "() => document.getElementById('cf-tx').open && document.querySelector("
                       "\"#can-form input[name='tx.max_age_ms']\").closest('details').open", 3000):
        bad.append("CAN form: a required field left empty in a folded section does not open it")
    page.wait_for_timeout(300)
    page.remove_listener("request", asked)
    if sent:
        bad.append(f"CAN form: sent with a field left empty: {sent}")
    # the bar: in view at the bottom of the window from 721 px on; Delete last, apart
    for width, want in ((1280, "sticky"), (721, "sticky"), (720, "static"), (390, "static")):
        page.set_viewport_size({"width": width, "height": 800})
        pos = page.evaluate("() => getComputedStyle(document.querySelector('#can-form .form-bar')).position")
        if pos != want:
            bad.append(f"CAN form: the action bar is {pos} at {width} px, not {want}")
    page.set_viewport_size({"width": 1280, "height": 900})
    gap = page.evaluate("() => { const bar = document.querySelector('#can-form .form-bar');"
                        " const del = bar.lastElementChild, before = del.previousElementSibling;"
                        " return del.id === 'can-form-delete' ? del.getBoundingClientRect().left"
                        " - before.getBoundingClientRect().right : -1; }")
    if gap < 40:
        bad.append(f"CAN form: Delete is not last and apart in the bar (gap {gap})")
    # (can.js asks before the changed form is left: Playwright says yes to a beforeunload
    # dialog nobody listens to)
    page.goto(f"{base}/can/{BUS}")


def check_can_form_tab(page, base, bad):
    page.goto(f"{base}/can/{BUS}/edit")
    page.wait_for_selector("#can-form [data-form-index] a", state="attached")
    for width in (1280, 721):
        page.set_viewport_size({"width": width, "height": 800})
        # (the field before it focused, Notes in the window but where the bar is: a caret
        # the browser sees needs no scrolling, unless the page says what the bar covers)
        page.evaluate("() => { document.querySelectorAll('#can-form details.fsec')"
                      ".forEach(d => { d.open = d.id === 'cf-record'; });"
                      " const n = document.querySelector('#can-form textarea[name=notes]');"
                      " window.scrollBy(0, n.getBoundingClientRect().bottom - (window.innerHeight - 4));"
                      " document.querySelector(\"#can-form input[name='record.ring_frames']\")"
                      ".focus({preventScroll: true}); }")
        page.keyboard.press("Tab")
        page.wait_for_timeout(200)
        got = page.evaluate("() => { const a = document.activeElement;"
                            " const r = a.getBoundingClientRect();"
                            " const b = document.querySelector('#can-form .form-bar').getBoundingClientRect();"
                            " return [a.name || a.id, Math.round(r.top), Math.round(r.bottom), Math.round(b.top)]; }")
        if got[0] != "notes" or got[2] > got[3] + 1:
            bad.append(f"CAN form @{width}: Tab to {got[0]!r} leaves it at {got[1]}-{got[2]} px, "
                       f"the bar from {got[3]} px")
    page.set_viewport_size({"width": 1280, "height": 900})


TITLE_OVER_BADGE_JS = """() => [...document.querySelectorAll('#can-form .fsec-head')].filter(h => h.offsetParent)
  .map(h => {
    const b = h.querySelector('[data-changed]');
    if (!b || b.hidden) return null;
    const range = document.createRange();
    range.selectNodeContents(h.querySelector('.fsec-title'));
    const t = range.getBoundingClientRect(), r = b.getBoundingClientRect();
    return t.right > r.left + 1 && t.left < r.right - 1 && t.bottom > r.top + 1 && t.top < r.bottom - 1
      ? h.parentElement.id + ' ' + Math.round(t.right) + ' > ' + Math.round(r.left) : null;
  }).filter(x => x)"""


def check_can_form_phone(page, base, bad):
    page.set_viewport_size({"width": 390, "height": 800})
    for lang in ("en", "tr"):
        page.goto(f"{base}/lang/{lang}?next=/can/new")
        page.wait_for_selector("#can-form [data-form-index] a", state="attached")
        # (Lending, the longest title, with a badge: a SocketCAN adapter that may be lent)
        page.select_option("#can-form select[name='adapter.backend']", "socketcan")
        page.click("#cf-lend > summary")
        page.check("#can-form input[name='lend.enabled']")
        if not until(page, "() => { const b = document.querySelector('#cf-lend > summary [data-changed]');"
                           " return b && !b.hidden; }", 3000):
            bad.append(f"CAN form @390 {lang}: Lending's badge is not shown")
        over = page.evaluate(TITLE_OVER_BADGE_JS)
        if over:
            bad.append(f"CAN form @390 {lang}: a section's title runs over its badge: {over}")
        wide = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        if wide > 1:
            bad.append(f"CAN form @390 {lang}: the page scrolls {wide} px sideways")
    page.goto(f"{base}/lang/en?next=/can")
    page.set_viewport_size({"width": 1280, "height": 900})


def check_notifications(page, base, bad):
    page.goto(f"{base}/settings#notifications")
    page.wait_for_selector("#notifications [data-ev-group]")
    group = "#notifications [data-ev-group]:first-of-type"
    boxes = f"{group} [data-ev] input[type=checkbox]"
    names = page.evaluate("() => [...document.querySelectorAll('#notifications [data-ev] input')].map(i => i.name)")
    if len(names) != len(set(names)) or not all(n.startswith("notify_event_") for n in names):
        bad.append(f"notifications: the events' boxes {names[:5]}…")
    page.check(f"{group} [data-ev-all]")
    if not all(page.eval_on_selector_all(boxes, "bs => bs.map(b => b.checked)")):
        bad.append("notifications: All does not tick the area's events")
    page.locator(boxes).first.uncheck()
    if not page.eval_on_selector(f"{group} [data-ev-all]", "b => b.indeterminate && !b.checked"):
        bad.append("notifications: some ticked, All is not half ticked")
    page.check(f"{group} [data-ev-all]")
    page.uncheck(f"{group} [data-ev-all]")
    if any(page.eval_on_selector_all(boxes, "bs => bs.map(b => b.checked)")):
        bad.append("notifications: All unticked leaves events ticked")


# Settings' sections, the index's links (and those marked) and where things are
SETTINGS_JS = r"""() => {
  const nav = document.querySelector('[data-settings-index]');
  const box = el => { const r = el.getBoundingClientRect(); return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width}; };
  const at = a => a.getAttribute('href').slice(1);
  const act = document.activeElement, cur = nav.querySelector('a[aria-current]');
  return {sections: [...document.querySelectorAll('section.panel[id]')].map(s => s.id),
          links: [...nav.querySelectorAll('a')].map(at),
          current: [...nav.querySelectorAll('a[aria-current]')].map(at),
          currentBox: cur && box(cur), open: nav.querySelector('details').open,
          summaryShown: nav.querySelector('summary').checkVisibility(),
          linksShown: [...nav.querySelectorAll('a')].some(a => a.checkVisibility()),
          nav: box(nav), first: box(document.querySelector('section.panel')),
          account: box(document.getElementById('account')),
          focus: act && act.tagName + '#' + ((act.closest('section') || {}).id || ''),
          tabindex: act && act.getAttribute('tabindex'), hash: location.hash,
          scrollWidth: document.documentElement.scrollWidth, width: window.innerWidth,
          main: (m => m.clientWidth - parseFloat(getComputedStyle(m).paddingLeft)
                      - parseFloat(getComputedStyle(m).paddingRight))(document.querySelector('main')),
          position: getComputedStyle(nav).position};
}"""


def check_settings_index(browser, page, base, bad):
    def state():
        return page.evaluate(SETTINGS_JS)

    def marked(sid):
        return until(page, "id => { const a = document.querySelectorAll('[data-settings-index] "
                           "a[aria-current]'); return a.length === 1 && a[0].hash === '#' + id; }",
                     5000, sid)

    def expected():   # the section being read, by the rule of app.js 13 (no link followed)
        return page.evaluate("""() => {
          const s = [...document.querySelectorAll('section.panel[id]')], h = innerHeight;
          if (scrollY > 0 && h + scrollY >= document.documentElement.scrollHeight - 2) return s[s.length - 1].id;
          let pick = s[0];
          for (const x of s) { if (x.getBoundingClientRect().top <= h * 0.35 + 1) pick = x; else break; }
          return pick.id; }""")

    def settle():   # (a few frames: the observers' answers and the marks they set are in)
        page.evaluate("() => new Promise(done => { let n = 0; const f = () => ++n < 4 ? "
                      "requestAnimationFrame(f) : setTimeout(done, 250); requestAnimationFrame(f); })")

    def follow(sid, how):
        settle()
        st = state()
        top = page.evaluate("id => document.getElementById(id).getBoundingClientRect().top", sid)
        if st["focus"] != f"H2#{sid}" or st["tabindex"] != "-1" or not 0 <= top <= 40:
            bad.append(f"settings index: {how} #{sid}: focus {st['focus']} (tabindex "
                       f"{st['tabindex']}), the section at {top:.0f} px")
        if st["hash"] != f"#{sid}" or st["current"] != [sid]:
            bad.append(f"settings index: {how} #{sid}: address {st['hash']}, marked {st['current']}")

    nav = "[data-settings-index]"
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{base}/settings")
    if not until(page, "() => document.querySelector('[data-settings-index] details').open", 10000):
        bad.append("settings index: not open beside the sections at 1280 px")
        return
    st = state()
    if st["links"] != st["sections"] or len(st["sections"]) != 24:
        bad.append(f"settings index: links {st['links']} for the sections {st['sections']}")
    if not marked("account"):
        bad.append(f"settings index: at the top, {state()['current']} marked, not account")
    if st["position"] != "sticky" or st["nav"]["right"] > st["first"]["left"] or st["first"]["width"] != 520:
        bad.append(f"settings index at 1280 px: {st['position']}, index {st['nav']}, panel {st['first']}")
    page.evaluate("() => window.scrollTo(0, 3000)")
    if abs(state()["nav"]["top"] - 16) > 1:
        bad.append(f"settings index: not in view while the page scrolls (top {state()['nav']['top']})")
    page.click(f"{nav} a[href='#notifications']")
    follow("notifications", "a click on")
    page.focus(f"{nav} a[href='#users']")
    page.keyboard.press("Enter")
    follow("users", "Enter on")
    # the page moved without the wheel or keys (a scrollbar dragged, a middle-click scroll),
    # or the focus gone into another section: the mark follows again
    page.evaluate("() => window.scrollBy(0, Math.round(innerHeight * 0.6))")
    settle()
    if state()["current"] != [expected()]:
        bad.append(f"settings index: 60 % down from #users, {state()['current']} marked, not {expected()}")
    page.click(f"{nav} a[href='#notifications']")
    follow("notifications", "a click on")
    page.evaluate("() => window.scrollBy(0, -Math.round(innerHeight * 0.6))")
    settle()
    if state()["current"] != ["cluster-settings"]:
        bad.append(f"settings index: 60 % up from #notifications, {state()['current']} marked")
    page.click(f"{nav} a[href='#users']")
    follow("users", "a click on")
    page.focus("#ldap input[name]:not([type=hidden])")
    settle()
    if state()["current"] != [expected()] or state()["focus"] != "INPUT#ldap":
        bad.append(f"settings index: the focus in #ldap ({state()['focus']}), {state()['current']} "
                   f"marked, not {expected()}")
    # a short section (the next one's top near the line), one near the end: it stays marked
    for sid in ("audit-log", "change-history"):
        page.click(f"{nav} a[href='#{sid}']")
        follow(sid, "a click on")
    # ... also when the address names it as the page loads (a link, a reload), until the
    # user scrolls - also once Bootloader profiles, above #change-history, is filled in after
    # that (its answers held back here until then): the page grows above the section, which
    # the browser keeps in its place in the window
    held, holding = [], [False]

    def hold(route):
        if holding[0]:
            held.append(route)
        else:
            route.continue_()
    page.route("**/api/bootenv**", hold)
    for sid, how in (("change-history", "address"), ("audit-log", "address"), ("change-history", "reload")):
        holding[0] = True
        if how == "reload":
            page.click(f"{nav} a[href='#{sid}']")
            page.reload()
        else:
            page.goto("about:blank")
            page.goto(f"{base}/settings#{sid}")
        page.wait_for_selector("section.panel")
        settle()
        holding[0] = False
        while held:
            held.pop(0).continue_()
        if not until(page, "() => !document.getElementById('bootloader-profiles').textContent.includes('Loading')",
                     15000):
            bad.append("settings index: Bootloader profiles was not filled in")
        settle()
        if state()["current"] != [sid]:
            bad.append(f"settings index: /settings#{sid} ({how}) marks {state()['current']}")
    page.unroute("**/api/bootenv**", hold)
    page.mouse.move(700, 450)   # (over the sections)
    for _ in range(4):
        page.mouse.wheel(0, 300)
    if not until(page, "() => !document.querySelector(\"[data-settings-index] a[href='#audit-log']\")"
                       ".hasAttribute('aria-current')", 5000):
        bad.append(f"settings index: scrolled away from #audit-log, {state()['current']} marked")
    # the window made narrower and wider again: the fold closes, then opens beside them again
    page.set_viewport_size({"width": 1000, "height": 900})
    settle()
    st = state()
    if st["open"] or not st["summaryShown"]:
        bad.append(f"settings index: made 1000 px wide, open {st['open']}, summary shown {st['summaryShown']}")
    page.set_viewport_size({"width": 1280, "height": 900})
    settle()
    st = state()
    if not st["open"] or st["summaryShown"] or st["position"] != "sticky":
        bad.append(f"settings index: made 1280 px wide again, open {st['open']}, summary shown "
                   f"{st['summaryShown']}, {st['position']}")
    page.evaluate("() => document.getElementById('tls').scrollIntoView()")
    if not marked("tls"):
        bad.append(f"settings index: scrolled to #tls, {state()['current']} marked")
    page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
    if not marked("backups"):
        bad.append(f"settings index: at the end of the page, {state()['current']} marked")
    st = state()   # (the index is taller than the window here: its marked link in view)
    if st["currentBox"] and not st["nav"]["top"] - 1 <= st["currentBox"]["top"] <= \
            st["currentBox"]["bottom"] <= st["nav"]["bottom"] + 1:
        bad.append(f"settings index: the marked link {st['currentBox']} is out of its view {st['nav']}")
    # ... and the whole index fits above the sections' end: its first and last links reachable
    ends = page.evaluate("""() => { const nav = document.querySelector('[data-settings-index]');
      const a = [...nav.querySelectorAll('a')], box = el => el.getBoundingClientRect(), out = {};
      nav.scrollTop = 0; out.first = Math.round(box(a[0]).top); out.navTop = Math.round(box(nav).top);
      nav.scrollTop = nav.scrollHeight; out.last = Math.round(box(a[a.length - 1]).bottom);
      out.navBottom = Math.round(box(nav).bottom); out.window = innerHeight; return out; }""")
    if ends["navTop"] < 0 or ends["first"] < max(0, ends["navTop"] - 1) or \
            ends["last"] > min(ends["window"], ends["navBottom"] + 1):
        bad.append(f"settings index at the end of the page: cut off {ends}")
    # a short window, the page at the top (the index below the top bar): its last link can
    # be brought into the window by scrolling the index; at its end the wheel scrolls the page
    page.set_viewport_size({"width": 1280, "height": 780})
    page.goto(f"{base}/settings")
    page.wait_for_selector("section.panel")
    settle()
    end = page.evaluate("""() => { const nav = document.querySelector('[data-settings-index]');
      nav.scrollTop = nav.scrollHeight; const a = [...nav.querySelectorAll('a')].pop();
      const r = a.getBoundingClientRect(), b = nav.getBoundingClientRect();
      return {y: window.scrollY, link: [Math.round(r.top), Math.round(r.bottom)],
              nav: [Math.round(b.top), Math.round(b.bottom)], window: window.innerHeight}; }""")
    if end["y"] != 0 or end["link"][1] > end["window"] or not \
            end["nav"][0] - 1 <= end["link"][0] <= end["link"][1] <= end["nav"][1] + 1:
        bad.append(f"settings index at 1280x780, page at the top: its last link can't be reached {end}")
    box = page.locator(nav).bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    # (set by the script above, its end can be a part of a pixel past the one the wheel knows:
    # the first turn goes into that)
    for _ in range(2):
        page.mouse.wheel(0, 300)
        if until(page, "() => window.scrollY > 0", 2500):
            break
    else:
        bad.append("settings index: the wheel over it, at its end, does not scroll the page")
    # a narrow window: folded above the sections; opened, a link leads to its section
    page.set_viewport_size({"width": 390, "height": 900})
    page.goto(f"{base}/settings")
    page.wait_for_selector("section.panel")
    st = state()
    if st["open"] or st["linksShown"] or st["position"] == "sticky" or st["nav"]["bottom"] > st["account"]["top"]:
        bad.append(f"settings index at 390 px: open {st['open']}, {st['position']}, {st['nav']} "
                   f"vs the first section {st['account']}")
    page.click(f"{nav} summary")
    page.click(f"{nav} a[href='#import']")
    follow("import", "a click (390 px) on")
    # no width scrolls sideways; open beside the sections from 1100 px on, folded below
    for w in (1440, 1280, 1100, 1024, 960, 768, 390):
        page.set_viewport_size({"width": w, "height": 900})
        page.goto(f"{base}/settings")
        page.wait_for_selector("section.panel")
        st = state()
        wide = w >= 1100
        if st["scrollWidth"] > w + 1 or st["nav"]["right"] > w or st["open"] != wide or \
                (wide and st["nav"]["right"] > st["first"]["left"]) or \
                st["first"]["width"] != min(520, st["main"]):
            bad.append(f"settings index at {w} px: page {st['scrollWidth']} px wide, open {st['open']}, "
                       f"index {st['nav']}, first section {st['first']}")
    # a viewer: the four sections a viewer has, each with its link
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    other = ctx.new_page()
    other.goto(f"{base}/lang/en?next=/login")
    other.fill("input[name=username]", "viewer")
    other.fill("input[name=password]", PASSWORD)
    other.click("form[action$='/login'] button[type=submit]")
    other.wait_for_url(f"{base}/")
    other.goto(f"{base}/settings")
    other.wait_for_selector("section.panel")
    st = other.evaluate(SETTINGS_JS)
    if st["links"] != st["sections"] or st["sections"] != ["account", "access-tokens", "admin-interface",
                                                           "change-history"]:
        bad.append(f"settings index (viewer): links {st['links']} for the sections {st['sections']}")
    ctx.close()
    page.set_viewport_size({"width": 1280, "height": 900})


def check_plot(page, base, bad):
    token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")

    def call(method, path, body=None, raw=None):
        r = page.request.fetch(base + "/api/can" + path, method=method, data=raw if raw is not None
                               else json.dumps(body or {}),
                               headers={"X-CSRF-Token": token, "Content-Type":
                                        "application/octet-stream" if raw is not None else "application/json"})
        if r.status >= 300:
            bad.append(f"plot set-up: {method} {path} -> {r.status} {r.text()[:200]}")
    call("PUT", f"/buses/{BUS}/databases/controls.dbc?attach=1", raw=DBC.encode())
    call("POST", f"/buses/{BUS}/restbus/start", {"nodes": ["SIM"]})
    page.goto(f"{base}/can/{BUS}#signals")
    row = page.locator("[data-sig-body] tr", has_text="Speed")
    try:
        row.wait_for(timeout=30000)
    except Exception:
        bad.append("plot: the simulated Speed signal is not shown")
        return
    row.locator("input[type=checkbox]").check()
    if not until(page, "() => { const c = document.querySelector('.sig-canvas');"
                       " return c && c._data && c._data.pts.length > 5; }", 20000):
        bad.append("plot: no values plotted")
        return
    cv = page.locator(".sig-canvas").first
    box = cv.bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5)
    tip = page.locator(".sig-tip").first
    if not tip.is_visible() or "km/h" not in tip.text_content():
        bad.append(f"plot: no readout under the pointer ({tip.text_content()!r})")
    page.mouse.move(box["x"] - 40, box["y"] - 40)
    cv.focus()
    if not tip.is_visible() or "latest" not in tip.text_content():
        bad.append(f"plot: the keyboard's readout does not start at the latest ({tip.text_content()!r})")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")
    if "before the latest" not in tip.text_content():
        bad.append(f"plot: ← does not go back ({tip.text_content()!r})")
    said = cv.get_attribute("aria-valuetext") or ""
    if cv.get_attribute("role") != "slider" or "km/h" not in said or "before the latest" not in said:
        bad.append(f"plot: not a slider saying the readout ({cv.get_attribute('role')}, {said!r})")
    page.keyboard.press("End")
    if "latest" not in tip.text_content() or "before" in tip.text_content():
        bad.append(f"plot: End does not go to the latest ({tip.text_content()!r})")
    page.keyboard.press("Escape")
    if tip.is_visible():
        bad.append("plot: Escape does not hide the readout")
    # the line in the theme's series colour, drawn again at once in the other theme's (a
    # flat line, the simulation's start value: whole pixels of that colour)
    def pixels(hex_colour):
        return cv.evaluate("""(c, hex) => { const want = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
          const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data; let n = 0;
          for (let i = 0; i < d.length; i += 4)
            if (d[i] === want[0] && d[i + 1] === want[1] && d[i + 2] === want[2]) n++;
          return n; }""", hex_colour)
    series = page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--series-1').trim()")
    if not pixels(series):
        bad.append(f"plot: no line in the series colour {series}")
    page.click("[data-theme-toggle]")
    page.wait_for_timeout(300)
    light = page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--series-1').trim()")
    if light == series or not pixels(light):
        bad.append(f"plot: not drawn in the other theme's series colour ({series} -> {light})")
    page.click("[data-theme-toggle]")


def check_database_upload(page, base, bad):
    """The CAN Signals tab: an uploaded database's counts, and its row's labels."""
    page.goto(f"{base}/can/{BUS}#signals")
    page.wait_for_selector("#db-send")
    for n, m, want in ((1, 1, "one.dbc: 1 message, 1 signal."),
                       (2, 3, "one.dbc: 2 messages, 3 signals.")):
        db = {"name": "one.dbc", "attached": True, "loaded": True, "messages": n, "signals": m,
              "format": "dbc", "size": 100, "warnings": []}
        page.route("**/databases/one.dbc?*", lambda route, _r, d=db: route.fulfill(
            json={"database": d, "databases": [d], "warnings": []}))
        page.set_input_files("#db-file", {"name": "one.dbc", "mimeType": "text/plain",
                                          "buffer": b"x"})
        page.click("#db-send")
        if not until(page, "w => document.querySelector('[data-db-msg]').textContent.includes(w)",
                     10000, want):
            bad.append("database upload: says " + repr(page.text_content("[data-db-msg]"))
                       + f", not {want!r}")
        page.unroute("**/databases/one.dbc?*")
    labels = page.eval_on_selector_all("[data-dbs-body] td[data-label]",
                                       "l => l.map(td => td.dataset.label)")
    if "Messages / signals" not in labels:
        bad.append(f"database row: labels {labels}")


def check_late_answer(page, base, bad):
    """A row action's answer after the table was replaced: htmx sends its afterRequest to the
    removed button alone, so app.js (0b) sends it again on the document."""
    page.goto(base + "/")
    asked = f"m-{GAMMA}-copy"
    page.wait_for_selector("#" + asked, state="attached")
    held = []
    page.route("**/api/mappings/*/duplicate", lambda route: held.append(route))
    # clicked once htmx has taken in the table it is in (it wires swapped-in buttons when
    # they settle — at once since #292; a click before then does nothing), checked and
    # clicked in one go
    page.wait_for_function(
        "id => { const b = document.getElementById(id);"
        " if (!b || b.closest('.htmx-added, .htmx-settling')) return false;"
        " window.__asked = b; b.click(); return true; }", arg=asked)
    t = time.monotonic()
    while not held and time.monotonic() - t < 10:
        page.wait_for_timeout(50)
    if not held:
        bad.append("late answer: the copy was not asked")
        return
    # the table replaced meanwhile, as its refresh does, and the button that asked with it
    page.evaluate("u => htmx.ajax('GET', u, {target: '#mappings', swap: 'innerHTML'})",
                  base + "/api/status")
    if not until(page, "() => !document.contains(window.__asked)", 10000):
        bad.append("late answer: the table was not replaced")
    held[0].continue_()
    if not until(page, "() => document.getElementById('ui-status').textContent.includes('Copied as')",
                 10000):
        bad.append("late answer: a copy answered after the table was replaced said nothing")
    page.unroute("**/api/mappings/*/duplicate")


def check_fresh_rows(page, base, bad):
    """(#292) A click on a row's button right after a refresh brought the table: htmx wires
    swapped-in content when it settles the swap, by default 20 ms later, and a click before
    then did nothing. The table's own refresh (refreshMappings, the hash it sends dropped so
    the server sends the table again, as when its content changed), then gamma's Start
    clicked 0 or 5 ms after the swap; its request is answered here (gamma stays stopped)."""
    page.goto(base + "/")
    run = f"m-{GAMMA}-run"
    if not present(page, "#" + run):
        bad.append("fresh rows: no Start button for gamma")
        return
    asked = []
    path = f"**/api/mappings/{GAMMA}/start"
    page.route(path, lambda route: (asked.append(route.request.url), route.fulfill(status=204)))
    page.evaluate("""id => {
        window.__fresh = {armed: false, delay: 0, clicked: 0};
        document.addEventListener("htmx:afterSwap", function (e) {
          const f = window.__fresh;
          if (!f.armed || !e.target || e.target.id !== "mappings") return;
          f.armed = false;
          setTimeout(function () { document.getElementById(id).click(); f.clicked++; }, f.delay);
        });
      }""", run)
    tries, got = 8, {}
    for delay in (0, 5):
        got[delay] = 0
        for _ in range(tries):
            before = len(asked)
            n = page.evaluate("""d => { const f = window.__fresh; f.delay = d; f.armed = true;
                document.getElementById("mappings").removeAttribute("data-hash");
                htmx.trigger(document.body, "refreshMappings"); return f.clicked; }""", delay)
            # (a refresh already on its way takes this one's place: the next one, 2 s on, swaps)
            if not until(page, "n => window.__fresh.clicked > n", 6000, n):
                bad.append("fresh rows: the table's refresh did not swap it")
                break
            t = time.monotonic()
            while len(asked) == before and time.monotonic() - t < 2:
                page.wait_for_timeout(20)
            got[delay] += len(asked) > before
    page.unroute(path)
    if any(got[d] < tries for d in got):
        bad.append(f"fresh rows: clicks on Start that reached the server, of {tries}, by ms "
                   "after the refresh's swap: " + ", ".join(f"{d} ms: {got[d]}" for d in got))


def menu_keys(page, bad, where, rid, items):
    """A row's More menu by the keyboard: Enter opens it on its first item, ↓ ↑ Home End move
    round its items (ids {rid}-{item}), Escape closes it and gives the focus back to More."""
    toggle, menu = f"#{rid}-more", f"#{rid}-menu"
    page.focus(toggle)
    page.keyboard.press("Enter")
    if not page.is_visible(menu) or active(page) != f"{rid}-{items[0]}" \
            or page.get_attribute(toggle, "aria-expanded") != "true":
        bad.append(f"{where} menu: Enter does not open it on its first item ({active(page)})")
    steps = [("ArrowDown", items[1 % len(items)]), ("End", items[-1]), ("ArrowDown", items[0]),
             ("ArrowUp", items[-1]), ("Home", items[0])]
    for key, want in steps:
        page.keyboard.press(key)
        if active(page) != f"{rid}-{want}":
            bad.append(f"{where} menu: {key} goes to {active(page)}, not {want}")
    page.keyboard.press("Escape")
    if page.is_visible(menu) or active(page) != f"{rid}-more" \
            or page.get_attribute(toggle, "aria-expanded") != "false":
        bad.append(f"{where} menu: Escape does not close it and give the focus back ({active(page)})")


def menu_holds(page, bad, where, rid, table, change, changed, seconds):
    """While a row's menu is open its table's own refresh is held back (the same row, the
    menu still open, although the table changed: `change()`, then a refresh answered); once
    it is closed, the next refresh shows the change (`changed`, a JS test)."""
    answers = []

    def seen(r):
        if r.url.split("?")[0].endswith(table) and r.status == 200:
            answers.append(r.url)
    page.focus(f"#{rid}-more")
    page.keyboard.press("Enter")
    page.evaluate("id => { window.__toggle = document.getElementById(id); }", f"{rid}-more")
    page.on("response", seen)
    change()
    page.wait_for_timeout(seconds * 1000)
    page.remove_listener("response", seen)
    if not answers:
        bad.append(f"{where} menu: no refresh of {table} answered while it was open")
    if not page.is_visible(f"#{rid}-menu") or not page.evaluate(
            "id => window.__toggle === document.getElementById(id)", f"{rid}-more"):
        bad.append(f"{where} menu: its table was refreshed while it was open")
    page.keyboard.press("Escape")
    if not until(page, changed, (seconds + 4) * 1000):
        bad.append(f"{where} menu: closed, its table is not refreshed")


def check_can_menu(page, base, bad):
    page.goto(f"{base}/can")
    rid, other = f"cb-{BUS}", f"cb-{PEER}"
    for sel in (f"#{rid}-more", f"#{rid}-edit", f"#{other}-run"):
        if not present(page, sel):
            bad.append(f"CAN row menu: no {sel} on /can")
            return
    menu_keys(page, bad, "CAN row", rid, ["restart", "edit", "delete"])
    if page.get_attribute(f"#{rid}-edit", "href") != f"/can/{BUS}/edit":
        bad.append(f"CAN row menu: Edit is no link to the form ({page.get_attribute(f'#{rid}-edit', 'href')})")
    token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")

    def stop_other():
        r = page.request.post(f"{base}/api/can/buses/{PEER}/stop", headers={"X-CSRF-Token": token})
        if r.status != 200:
            bad.append(f"CAN row menu: stopping {PEER} answered {r.status}")
    menu_holds(page, bad, "CAN row", rid, "/api/can/table", stop_other,
               f"() => (document.getElementById('{other}-run') || {{}}).textContent === 'Start'", 3)
    # Restart chosen from the menu: can.js acts (asks first only with clients), says so; the
    # menu closes and More has the focus, also once the table is refreshed (htmx gives it to
    # the new row's More, the same id)
    asked = []

    def answer(d):
        asked.append(d.message)
        d.accept()
    page.on("dialog", answer)
    page.focus(f"#{rid}-more")
    page.keyboard.press("Enter")        # on Restart
    page.keyboard.press("Enter")
    if not until(page, "() => document.getElementById('ui-status').textContent.includes('restarted')", 10000):
        bad.append(f"CAN row menu: Restart says nothing ({asked})")
    if page.is_visible(f"#{rid}-menu") or active(page) != f"{rid}-more":
        bad.append(f"CAN row menu: after Restart the menu is open or More has no focus ({active(page)})")
    page.remove_listener("dialog", answer)
    page.evaluate("id => { window.__toggle = document.getElementById(id); }", f"{rid}-more")
    page.request.post(f"{base}/api/can/buses/{PEER}/start", headers={"X-CSRF-Token": token})
    if not until(page, f"() => (document.getElementById('{other}-run') || {{}}).textContent === 'Stop'", 8000):
        bad.append("CAN row menu: the table did not show the other bus started")
    if not until(page, "id => window.__toggle !== document.getElementById(id) && document.activeElement"
                       " && document.activeElement.id === id", 3000, f"{rid}-more"):
        bad.append(f"CAN row menu: the refreshed table's More has no focus ({active(page)})")
    # Edit, a link: Space goes there as Enter does
    page.focus(f"#{rid}-more")
    page.keyboard.press("Enter")
    page.keyboard.press("ArrowDown")    # Edit
    if active(page) != f"{rid}-edit":
        bad.append(f"CAN row menu: ↓ from Restart goes to {active(page)}, not Edit")
        return
    page.keyboard.press(" ")
    try:
        page.wait_for_url(f"**/can/{BUS}/edit", timeout=10000)
    except Exception:
        bad.append(f"CAN row menu: Space on Edit does not go to the form ({page.url})")


def check_cluster_menu(page, base, bad):
    page.goto(f"{base}/")
    more = f"#cluster [id$='-{REMOTE}-more']"
    try:
        page.wait_for_selector(more, timeout=30000)
    except Exception:
        bad.append("cluster row: the peer's mapping has no More menu "
                   f"({page.text_content('#cluster')[:300]!r})")
        return
    rid = page.get_attribute(more, "id")[:-len("-more")]
    if not page.evaluate("id => { const h = document.getElementById(id);"
                         " return !!(h && h.getAttribute('href') && h.closest('.row-actions')); }",
                         f"{rid}-history"):
        bad.append("cluster row: History is not with the row's buttons")
    menu_keys(page, bad, "cluster row", rid, ["restart", "edit"])
    token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")
    own = f"[id$='-{ALPHA}-name']"   # this node's alpha, in the cluster table too

    def stop_alpha():
        r = page.request.post(f"{base}/api/mappings/{ALPHA}/stop", headers={"X-CSRF-Token": token})
        if r.status != 200:
            bad.append(f"cluster row menu: stopping alpha answered {r.status}")
    menu_holds(page, bad, "cluster row", rid, "/api/cluster/status", stop_alpha,
               f"() => {{ const n = document.querySelector(\"#cluster {own}\");"
               " return n && n.closest('tr').querySelector('.state-stopped'); }", 6)
    # Edit chosen from it: the peer's form; its Cancel gives the focus back to More.
    # (The panel refreshes every 5 s: the menu is opened again if a refresh replaced the
    # button between the focus and the key, and Edit is chosen once it has the focus.)
    for _ in range(3):
        page.focus(f"#{rid}-more")
        page.keyboard.press("Enter")
        if page.get_attribute(f"#{rid}-more", "aria-expanded") == "true":
            break
    page.keyboard.press("ArrowDown")    # Edit
    if active(page) != f"{rid}-edit":
        bad.append(f"cluster row menu: ↓ goes to {active(page)}, not Edit")
    # (the refresh that showed alpha stopped may have swapped this row in just now: Edit is
    # chosen once htmx has wired it; the open menu holds the next refresh back)
    if not wired(page, f"{rid}-edit"):
        bad.append("cluster row menu: Edit is not wired by htmx 5 s after the panel's refresh")
    asked = []

    def seen(r):
        if "/api/cluster/peer-form" in r.url:
            asked.append(r.url)
    page.on("request", seen)
    page.keyboard.press("Enter")
    try:
        page.wait_for_selector("#form-panel form #form-cancel", timeout=15000)
    except Exception:
        bad.append(f"cluster row menu: Edit does not open the peer's form (peer-form asked "
                   f"{len(asked)}x; the panel: {page.text_content('#form-panel')[:200]!r})")
        return
    finally:
        page.remove_listener("request", seen)
    if page.is_visible(f"#{rid}-menu"):
        bad.append("cluster row menu: still open after Edit was chosen")
    page.click("#form-panel #form-cancel")
    if not until(page, "id => document.activeElement && document.activeElement.id === id",
                 5000, f"{rid}-more"):
        bad.append(f"cluster row menu: Cancel gives the focus to {active(page)}, not to the row's More")
    page.request.post(f"{base}/api/mappings/{ALPHA}/start", headers={"X-CSRF-Token": token})


def check_card_list(page, base, bad):
    """(#277) The serial + CAN timeline's list of cards (can-record.js; a running one is
    drawn again whenever its counts change, every 3 s): a card is kept while a pointer is
    pressed on its button or Space is held on it, so the button acts when released (Space
    clicks on its release); once drawn again, the keyboard
    focus that was on a card's button is on the new one (the same id). Its answers are given
    changed counts by the test, so every refresh would draw the cards again."""
    page.goto(f"{base}/can/timeline")
    token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")
    ids = []
    for label in ("first", "second"):
        r = page.request.post(f"{base}/api/can/timelines", data=json.dumps({"label": label, "buses": [BUS]}),
                              headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
        if r.status != 201:
            bad.append(f"card list: starting a timeline answered {r.status} {r.text()[:200]}")
            return
        ids.append(r.json()["id"])
    first, second = ids
    bumped, answers = [0], []

    def bump(route):   # (the list's answer with counts that change every time)
        try:
            resp = route.fetch()
            data = resp.json()
            bumped[0] += 1
            for tl in data.get("timelines", []):
                tl.setdefault("result", {})["items"] = 1000 + bumped[0]
            route.fulfill(response=resp, json=data)
        except Exception:   # (the page went elsewhere meanwhile: its request is gone)
            pass

    def seen(r):
        if r.url.split("?")[0].endswith("/api/can/timelines") and r.request.method == "GET":
            answers.append(r.url)

    def refreshes(n):
        """n refreshes of the list drawn (or held) since now: n + 1 answered, as the list
        asks again only once the answer before is handled (one at a time)."""
        want = len(answers) + n + 1
        end = time.monotonic() + 4 * (n + 1) + 6
        while len(answers) < want and time.monotonic() < end:
            page.wait_for_timeout(50)
        return len(answers) >= want

    page.route("**/api/can/timelines", bump)
    page.on("response", seen)
    try:
        page.reload()
        if not present(page, f"#tl-{first}-show") or not present(page, f"#tl-{second}-show"):
            bad.append("card list: the timelines' cards are not shown")
            return
        # a press on the first one's Show, a refresh with new counts, then the release
        title = "id => (document.querySelector('[data-tl-title]') || {}).textContent.includes(id)"
        if not until(page, title, 10000, second):
            bad.append("card list: the newest timeline is not the one shown")
        # (the button pressed is the one the pointerdown reached: the list may be drawn
        # again between finding the button and pressing it, by the test's own new counts)
        page.evaluate("() => { window.__btn = null; document.addEventListener('pointerdown', e => {"
                      " window.__btn = e.target.closest('button'); }, {capture: true, once: true}); }")
        box = None
        for _ in range(40):
            box = page.locator(f"#tl-{first}-show").bounding_box()
            if box:
                break
            page.wait_for_timeout(50)
        if not box:
            bad.append("card list: the first timeline's Show has no place on the page")
            return
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        pressed = page.evaluate("() => window.__btn && window.__btn.id")
        drawn = refreshes(1)
        kept = page.evaluate("() => document.contains(window.__btn)")
        page.mouse.up()
        if pressed != f"tl-{first}-show":
            bad.append(f"card list: the pointer pressed {pressed!r}, not the first timeline's Show")
        if not drawn:
            bad.append("card list: no refresh came while the pointer was pressed")
        if not kept:
            bad.append("card list: the card pressed on was drawn again under the pointer")
        if not until(page, title, 5000, first):
            bad.append("card list: Show pressed across a refresh did not act")
        # the focus on the button clicked, also once its card is drawn again (new counts)
        if not refreshes(1) or page.evaluate("() => document.contains(window.__btn)"):
            bad.append("card list: its card was not drawn again after the release")
        if active(page) != f"tl-{first}-show":
            bad.append(f"card list: a redraw took the focus from the button clicked ({active(page)})")
        # Space held on a card's button across a refresh (it clicks on its release): the
        # card is kept while it is held, and it acts (on the timeline not shown now)
        other = second if page.evaluate(title, first) else first
        page.focus(f"#tl-{other}-show")
        page.evaluate("id => { window.__key = document.getElementById(id); }", f"tl-{other}-show")
        page.keyboard.down(" ")
        drawn = refreshes(1)
        kept = page.evaluate("() => document.contains(window.__key)")
        page.keyboard.up(" ")
        if not drawn:
            bad.append("card list: no refresh came while Space was held")
        if not kept:
            bad.append("card list: the card was drawn again while Space was held on its button")
        if not until(page, title, 5000, other):
            bad.append("card list: Space held across a refresh did not act")
        # the keyboard: the focus stays on a card's button through a redraw, and Enter acts
        # (on the timeline not shown now)
        other = second if page.evaluate(title, first) else first
        page.focus(f"#tl-{other}-show")
        page.evaluate("id => { window.__key = document.getElementById(id); }", f"tl-{other}-show")
        if not refreshes(1) or page.evaluate("() => document.contains(window.__key)"):
            bad.append("card list: the focused card was not drawn again (new counts)")
        if active(page) != f"tl-{other}-show":
            bad.append(f"card list: a redraw took the keyboard focus from the card's button ({active(page)})")
        page.keyboard.press("Enter")
        if not until(page, title, 5000, other):
            bad.append("card list: Enter on the button after a redraw did not act")
    finally:
        page.remove_listener("response", seen)
        # (its route only; an answer it is changing then is let go quietly)
        page.unroute_all(behavior="ignoreErrors")
        for tid in ids:
            page.request.post(f"{base}/api/can/timelines/{tid}/stop", headers={"X-CSRF-Token": token})


def check_fleet_questions(page, base, bad):
    page.goto(base + "/fleet")
    if not present(page, "#fleet-nodes input[name=node]", 20000):
        bad.append("fleet: no table of nodes")
        return
    asked, held = [], []
    accept = [False]

    def answer(d):
        asked.append(d.message)
        if accept[0]:
            d.accept()
        else:
            d.dismiss()
    page.on("dialog", answer)
    page.route("**/api/fleet/action", lambda route: held.append(route))
    page.locator("#fleet-nodes input[name=node]").first.check()
    for action, words in (("approve", "Approve the release"), ("install", "Install the release"),
                          ("rollout", "Roll the release out")):
        del asked[:], held[:]
        accept[0] = False
        page.click(f"#fleet-{action}")
        page.wait_for_timeout(200)   # (a request would have gone out by now)
        if len(asked) != 1 or not asked[0].startswith(words):
            bad.append(f"fleet {action}: asked {asked}")
        if held:
            bad.append(f"fleet {action}: sent although the question was dismissed")
            while held:
                held.pop().fulfill(status=200, content_type="text/html", body="<p>stub</p>")
            continue
        accept[0] = True
        page.click(f"#fleet-{action}")
        t = time.monotonic()
        while not held and time.monotonic() - t < 10:
            page.wait_for_timeout(50)
        if not held:
            bad.append(f"fleet {action}: nothing sent once accepted")
            continue
        sent = held[0].request.post_data or ""
        if f"action={action}" not in sent or sent.count("action=") != 1 or "node=" not in sent:
            bad.append(f"fleet {action}: sent {sent}")
        on = page.evaluate("() => [...document.querySelectorAll('#fleet-form .toolbar button')]"
                           ".filter(b => !b.disabled).map(b => b.id)")
        if on:
            bad.append(f"fleet {action}: still enabled while it runs: {on}")
        held.pop().fulfill(status=200, content_type="text/html", body="<p id=stub-ok>stub</p>")
        if not until(page, "id => document.getElementById('stub-ok') &&"
                           " !document.getElementById(id).disabled", 10000, f"fleet-{action}"):
            bad.append(f"fleet {action}: the answer is not shown or the button stays off")
        page.evaluate("() => { document.getElementById('form-panel').textContent = ''; }")
    page.unroute("**/api/fleet/action")
    page.remove_listener("dialog", answer)


def check_history_download(page, base, bad):
    page.goto(base + "/")
    asked, got = [], []

    def answer(d):
        asked.append(d.type)
        d.dismiss()

    def export(route):
        got.append(route.request.method)
        route.fulfill(status=200, headers={"Content-Type": "text/csv",
                      "Content-Disposition": "attachment; filename=x.csv"}, body="a,b\n")
    page.on("dialog", answer)
    page.route("**/api/history/*/export?*", export)
    page.wait_for_selector(f"#m-{ALPHA}-history")
    page.click(f"#m-{ALPHA}-history")
    if not present(page, "#form-panel [data-h-download-toggle]"):
        bad.append("history: no Download in the panel")
        return
    page.click("[data-h-download-toggle]")
    page.select_option("[data-h-format]", "csv")
    page.click("[data-h-download] button[type=submit]")
    t = time.monotonic()
    while "GET" not in got and not asked and time.monotonic() - t < 10:
        page.wait_for_timeout(50)
    if "GET" not in got or asked:
        bad.append(f"history download: asked {asked}, requests {got}")
    # one event is "1 event", two are "2 events"
    for n, want in ((1, "1 event"), (2, "2 events")):
        events = [{"no": i + 1, "ts": 1766600000000000000 + i, "type": "mark", "sid": 0}
                  for i in range(n)]
        page.route("**/api/history/*/events?*", lambda route, _r, evs=events: route.fulfill(
            json={"events": evs, "sessions": {}, "complete": True, "last": len(evs)}))
        page.click("#form-panel [id$=-tab-events]") if n == 1 else page.click(
            "#form-panel [data-h-filters] button[type=submit]")
        if not until(page, "w => document.querySelector('#form-panel [data-h-status]')"
                           ".textContent === w", 10000, want):
            bad.append("history: says " + repr(page.text_content("#form-panel [data-h-status]"))
                       + f", not {want!r}")
        page.unroute("**/api/history/*/events?*")
    del asked[:]
    page.click("#history-close")
    if not until(page, "() => !document.querySelector('[data-h-download]')", 5000) or asked:
        bad.append(f"history: Close asked {asked}")
    page.unroute("**/api/history/*/export?*")
    page.remove_listener("dialog", answer)
    page.goto(base + "/history")
    for n, want in ((1, "1 session"), (2, "2 sessions")):
        rows = [{"sid": i, "node": "self", "node_kind": "self", "key": "m-x", "kind": "raw"}
                for i in range(n)]
        page.route("**/api/history/search?*", lambda route, _r, found=rows: route.fulfill(
            json={"sessions": found, "nodes": [], "complete": True}))
        page.click("#history-search-form button[type=submit]")
        if not until(page, "w => document.querySelector('[data-ho-status]').textContent === w",
                     10000, want):
            bad.append("session search: says " + repr(page.text_content("[data-ho-status]"))
                       + f", not {want!r}")
        page.unroute("**/api/history/search?*")


def check_card_labels(page, base, bad):
    """Cards of a narrow window: each label inside its cell, the value beside it."""
    page.set_viewport_size({"width": 390, "height": 800})
    try:
        page.goto(base + "/settings")
        got = page.evaluate("""() => {
          const t = document.createElement('table');
          t.className = 'grid stackable th-wrap';
          t.innerHTML = '<tbody><tr><td class="col-name">x</td>' +
            '<td data-label="Frames in / out by hand">1</td><td data-label="Sent">2</td>' +
            '<td data-label="Mappings in use now"><div>one</div><div>two</div><div>three</div></td>' +
            '</tr></tbody>';
          document.querySelector('main').prepend(t);
          return [...t.querySelectorAll('td[data-label]')].map(td => {
            const b = getComputedStyle(td, '::before'), r = document.createRange();
            r.selectNodeContents(td);
            const c = td.getBoundingClientRect(), v = r.getBoundingClientRect();
            return {label: td.dataset.label, high: parseFloat(b.height), cell: c.height,
                    line: parseFloat(b.lineHeight) || parseFloat(b.fontSize) * 1.2,
                    value: v.left - c.left - parseFloat(getComputedStyle(td).paddingLeft),
                    top: v.top - c.top};
          });
        }""")
        if got[0]["high"] < 1.5 * got[0]["line"]:
            bad.append(f"cards: the long label takes one line: {got[0]}")
        for g in got:
            if g["high"] + 1 > g["cell"]:
                bad.append(f"cards: label {g['high']:.0f} px in a cell of {g['cell']:.0f}: {g['label']}")
            if abs(g["value"]) > 1 or g["top"] > 6:
                bad.append(f"cards: the value is not beside its label: {g}")
    finally:
        page.set_viewport_size({"width": 1280, "height": 900})


def check_deleted_rows(page, base, peer_base, bad):
    """Rows of what was deleted live: a mapping on the dashboard, a CAN bus on /can and the
    peer's mapping in the LAN cluster panel; their Save as default and Back to default on one
    line from 1100 px (the actions column is as narrow as its buttons there), in English and
    Turkish, and the pages don't scroll sideways."""
    page.goto(f"{base}/")
    token = page.evaluate("() => document.querySelector('meta[name=csrf-token]').content")
    for url, headers in ((f"{base}/api/mappings/{GAMMA}", {"X-CSRF-Token": token}),
                         (f"{base}/api/can/buses/{PEER}", {"X-CSRF-Token": token}),
                         (f"{peer_base}/api/v1/mappings/{REMOTE}", {"Authorization": f"Bearer {TOKEN}"})):
        r = page.request.delete(url, headers=headers)
        if r.status not in (200, 204):
            bad.append(f"deleted rows: DELETE {url} answered {r.status}")
            return
    pages = (("/can", ("#can-buses tr[data-removed-bid]",)),
             ("/", ("#mappings tr[data-removed-mid]", "#cluster tr.live-removed .btn-group")))
    for lang in ("en", "tr"):
        page.goto(f"{base}/lang/{lang}?next=/")
        for w in (1440, 1280, 1100):
            page.set_viewport_size({"width": w, "height": 900})
            for path, sels in pages:
                page.goto(base + path)
                missing = [sel for sel in sels if not present(page, sel, 20000)]
                if missing:
                    bad.append(f"deleted rows: no {missing} on {path} ({lang})")
                    continue
                page.wait_for_timeout(300)
                for name in page.evaluate(ROW_LINES_JS):
                    bad.append(f"deleted rows: {lang} {path} @{w}: row buttons on two lines: {name}")
                for problem in page.evaluate(CHECK_JS):
                    bad.append(f"deleted rows: {lang} {path} @{w}: {problem}")
    page.goto(f"{base}/lang/en?next=/")
    page.set_viewport_size({"width": 1280, "height": 900})


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return skip("Playwright is not installed")
    socat = shutil.which("socat") and sys.platform.startswith("linux")
    pair, client = None, None
    if socat:
        from tests._socat import pty_pair_sync
        pair = pty_pair_sync()
    bad = []
    try:
        with Server(peer_config()) as peer, \
                Server(config(pair[1] if pair else "", peer.port)) as srv, sync_playwright() as pw:
            if pair:   # a connected client of beta
                port = next(m for m in srv.saved_config()["mappings"] if m["id"] == BETA)["network"]["port"]
                client = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                browser = pw.chromium.launch()
            except Exception as e:  # browser binary not downloaded
                return skip(f"Playwright's Chromium is not available ({type(e).__name__})")
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: m.type == "error" and errors.append(m.text))
            page.goto(f"{srv.base}/lang/en?next=/login")
            page.fill("input[name=username]", "admin")
            page.fill("input[name=password]", PASSWORD)
            page.click("form[action$='/login'] button[type=submit]")
            page.wait_for_url(f"{srv.base}/")
            page.wait_for_selector("#summary .sum")
            if socat:  # beta's client counted, then its 10 s no-data alarm
                until(page, "() => +document.querySelector('#sum-clients .sum-n').textContent === 1", 15000)
                until(page, "() => +document.querySelector('#sum-alert .sum-n').textContent === 1", 25000)
            check_summary(page, bad, socat)
            print(f"summary strip: counts{'' if socat else ' (no socat: no running mapping)'}, "
                  "filters, pressed state: " + ("OK" if not bad else "problems"), flush=True)
            n = len(bad)
            check_menu(page, bad)
            print("More menu by the keyboard: " + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_form(page, bad)
            print("mapping form: N changed, index, sections that apply, invalid field, action bar: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_can_form(page, srv.base, bad)
            print("CAN bus form: N changed, index, invalid field, action bar: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_can_form_tab(page, srv.base, bad)
            print("CAN bus form: Tab to Notes at 1280 and 721 px, above the sticky bar: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_can_form_phone(page, srv.base, bad)
            print("CAN bus form @390 (en, tr): section titles beside their badges, no sideways "
                  "scroll: " + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_notifications(page, srv.base, bad)
            print("Settings → Notifications: the areas' All boxes: " + ("OK" if len(bad) == n else "problems"),
                  flush=True)
            n = len(bad)
            check_settings_index(browser, page, srv.base, bad)
            print("Settings' index: links, sticky, all links reachable at the top and at the end, wheel "
                  "to the page, focus, marked section (clicks, short ones, addresses, scrolling, the page "
                  "moved, focus elsewhere), folded on a phone and when made narrower: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_plot(page, srv.base, bad)
            print("signal plot: readout by pointer and keyboard, theme: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_database_upload(page, srv.base, bad)
            print("CAN database upload: counts of one and more, the row's labels: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_late_answer(page, srv.base, bad)
            print("an action answered after the table was replaced: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_fresh_rows(page, srv.base, bad)
            print("(#292) a click 0 or 5 ms after a refresh swapped the table in reaches the "
                  "server: " + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_can_menu(page, srv.base, bad)
            print("a CAN bus's row menu: keyboard, refresh held while open, Restart, Edit as a link: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_cluster_menu(page, srv.base, bad)
            print("a peer's row menu in the LAN cluster panel: keyboard, refresh held while open, "
                  "Edit and Cancel: " + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_card_list(page, srv.base, bad)
            print("(#277) a CAN list of cards drawn again: a press across a redraw acts, the "
                  "focus stays: " + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_fleet_questions(page, srv.base, bad)
            print("Fleet updates: Approve, Install and Roll out ask first: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_history_download(page, srv.base, bad)
            print("History: a download asks nothing about unsaved changes, counts of one: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_card_labels(page, srv.base, bad)
            print("cards @390: labels of two lines inside their cells: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_deleted_rows(page, srv.base, peer.base, bad)
            print("rows deleted live: their buttons on one line from 1100 px (en, tr): "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            bad += [f"browser: {e}" for e in errors]
            browser.close()
    finally:
        if client is not None:
            client.close()
        if pair:
            pair[0].terminate()
            pair[0].wait()
    assert not bad, "UI controls:\n  " + "\n  ".join(bad)
    print("\nPASS: UI controls (menus, summary, form sections, CAN form sections, notification "
          "areas, settings index, plot readout, late answers, fresh rows, rows deleted live)")


if __name__ == "__main__":
    main()
