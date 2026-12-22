"""The web UI's controls of 3.10.0 in a real browser (Playwright + Chromium, opt-in like
tests/test_ui_layout.py):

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
  * a CAN signal's plot (a DBC database, the rest-bus simulation): a crosshair and a readout of the value and its
    time follow the pointer and the keyboard (← → Home End, Escape hides it), and the plot
    is drawn again in the other theme's colours;
  * an action whose answer comes after the table was replaced (its 2-second refresh: the
    row and the button that asked are gone) still says what it did.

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
from tests._server import Server, free_port

from ser2netweb import envvars
from ser2netweb.web.auth import hash_password

REQUIRED = envvars.get("SER2NETWEB_UI_TESTS") == "1"
PASSWORD = "controls-pass-1"
ALPHA, BETA, GAMMA = "uictlalpha01", "uictlbeta001", "uictlgamma01"
BUS, PEER = "uictlcanbus1", "uictlcanbus2"


def skip(why):
    if REQUIRED:
        raise AssertionError(f"SER2NETWEB_UI_TESTS=1 but {why}")
    print(f"SKIP browser controls test: {why} "
          "(pip install playwright && python -m playwright install chromium)")


def config(beta_port: str) -> dict:
    """alpha: enabled, its device missing (a problem), with two settings of "Clients and
    access" changed; beta: on a socat PTY when there is socat (running, a client, a 10 s
    no-data alarm), else disabled; gamma: disabled; two CAN buses on the simulated adapter."""
    def net(**more):
        return dict({"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": free_port()}, **more)
    return {
        "users": [{"username": "admin", "password_hash": hash_password(PASSWORD),
                   "role": "admin", "pwd_version": 1}],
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
    }


def until(page, js, ms=15000, arg=None):
    try:
        page.wait_for_function(js, arg=arg, timeout=ms)
        return True
    except Exception:
        return False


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


def check_late_answer(page, base, bad):
    """A row action's answer after the table was replaced: htmx sends its afterRequest to the
    removed button alone, so app.js (0b) sends it again on the document."""
    page.goto(base + "/")
    asked = f"m-{GAMMA}-copy"
    page.wait_for_selector("#" + asked, state="attached")
    held = []
    page.route("**/api/mappings/*/duplicate", lambda route: held.append(route))
    # clicked once htmx has taken in the table it is in (it wires swapped-in buttons when
    # they settle; a click before then does nothing), checked and clicked in one go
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
        with Server(config(pair[1] if pair else "")) as srv, sync_playwright() as pw:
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
            check_plot(page, srv.base, bad)
            print("signal plot: readout by pointer and keyboard, theme: "
                  + ("OK" if len(bad) == n else "problems"), flush=True)
            n = len(bad)
            check_late_answer(page, srv.base, bad)
            print("an action answered after the table was replaced: "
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
    print("\nPASS: UI controls (menu, summary, form sections, CAN form sections, notification "
          "areas, plot readout, late answers)")


if __name__ == "__main__":
    t0 = time.monotonic()
    main()
    print(f"({time.monotonic() - t0:.0f} s)")
