"""What the web UI's own scripts (app.js, history.js, history_overview.js, archive.js,
points.js) do when answers come late, fail or never come, and with what a user has typed but
not saved, in a real browser (Playwright + Chromium, opt-in like tests/web/test_ui_layout.py):

  * History tab: a narrow window's cards are labelled with the column headings (en, tr);
    Older / Newer with nothing more keep the events and say so, a jump past the last event
    leaves Older working; an answer that comes after a newer one's is left out (a search,
    Follow); Follow and paging use the filters applied, not those typed; an answer that
    breaks off doesn't stop Follow; a session's click asks for its events once and "More…"
    pressed twice lists each session once; a refused filter leaves no "Loading…", a
    deletion's confirmation stays; counts and gaps are worded (en, tr); an ended session and
    a server that can't be reached are said, and the tab is marked as not up to date;
  * All history: one hit is "1 session", an open session's counters are "—";
  * the archive page: a refused call is said as such, not as the destination's answer, and a
    host key that was not saved doesn't load the page again;
  * the mapping form: a field left invalid in a hidden block doesn't block the save; a
    Modbus point added or removed is an unsaved change, a wrong number left in the hidden
    rows blocks nothing; an answer that comes late replaces neither a form opened since nor
    what was typed since without asking, and a save refused that late is said;
  * the console stays open when another row's Edit fails;
  * the dashboard: a refresh without an answer marks the table, whose connection times then
    stand still; a client's title keeps what follows the time; a press on a count of the
    summary strip lasts across a refresh of the table.

Answers are held, refused or made up in the browser's network layer (page.route), so
nothing depends on how fast the server is.

Skipped when Playwright or its browser is missing, unless SER2NETWEB_UI_TESTS=1.

Run: python3 tests/web/test_ui_pages.py [check ...]
"""
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _history_data as data
from tests._server import Server, free_port

from ser2netweb import envvars
from ser2netweb.history.store import HistoryStore
from ser2netweb.web.auth import hash_password

REQUIRED = envvars.get("SER2NETWEB_UI_TESTS") == "1"
PASSWORD = "pages-pass-1"
ALPHA, BETA, GATEWAY = "uipgalpha001", "uipgbeta0001", "uipggateway1"
MANY = "a0000000000a"     # a line with 250 sessions
DEST = "7569706764657374"
CHECKS = []


def check(fn):
    CHECKS.append(fn)
    return fn


def skip(why):
    if REQUIRED:
        raise AssertionError(f"SER2NETWEB_UI_TESTS=1 but {why}")
    print(f"SKIP browser pages test: {why} "
          "(pip install playwright && python -m playwright install chromium)")


def config() -> dict:
    def net(**more):
        return dict({"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": free_port()}, **more)

    def mapping(mid, name, enabled=False, **more):
        return dict({"id": mid, "name": name, "enabled": enabled,
                     "serial": {"port": f"/dev/ser2net-ui-pages-{name}"}, "network": net()}, **more)
    point = {"unit": 1, "fn": 3, "dtype": "uint16"}
    return {
        "users": [{"username": "admin", "password_hash": hash_password(PASSWORD),
                   "role": "admin", "pwd_version": 1},
                  {"username": "sso", "password_hash": "", "role": "viewer", "source": "oidc"}],
        "mappings": [
            mapping(ALPHA, "alpha", True),   # (its device is missing: a problem)
            mapping(BETA, "beta"),
            mapping(GATEWAY, "gateway", network=net(protocol="modbus"), modbus_poll={"points": [
                {"name": "temp", "address": 0, **point}, {"name": "level", "address": 1, **point}]}),
            mapping(data.MAPPING_ID, "PLC-1"), mapping(MANY, "many")],
        "history": {"archive": {"destinations": [
            {"id": DEST, "name": "nas", "protocol": "sftp", "host": "192.0.2.9",
             "username": "u", "credentials": {"password": "x"}, "enabled": False}]}}}


def build_history(folder: str) -> None:
    data.build_all(folder)
    st = HistoryStore(os.path.join(folder, "m-" + MANY), "m-" + MANY, limit=50 * 1024 * 1024,
                      label="many", kind="mapping")
    for i in range(250):
        st.close_session(st.open_session("raw", f"10.0.1.{i}:5000", "", "", may_write=True),
                         "client-closed", bytes_in=8, bytes_out=0)
    st.close()


# ---- helpers -------------------------------------------------------------------------

ALERT = "() => document.getElementById('ui-alert').textContent.trim()"
NOTICE = "() => { const n = document.querySelector('[data-h-notice]'); return n.hidden ? '' : n.textContent; }"
STATUS = "() => document.querySelector('[data-h-status]').textContent"
ROWS = "() => document.querySelectorAll('tr.h-ev').length"
NAME = "() => (document.querySelector('#form-panel input[name=name]') || {}).value"
CLEAN = "() => { const f = document.querySelector('#form-panel form.mform'); if (f) f.removeAttribute('data-dirty'); }"


def until(page, js, ms=10000, arg=None) -> bool:
    try:
        page.wait_for_function(js, arg=arg, timeout=ms)
        return True
    except Exception:
        return False


def wait(page, cond, s=10.0) -> bool:
    """Wait (bounded) until cond(), a Python condition, is true; the page's events go on."""
    end = time.monotonic() + s
    while not cond():
        if time.monotonic() > end:
            return False
        page.wait_for_timeout(30)
    return True


def hold(page, path) -> list:
    """The requests for `path` from now on, held in the network layer."""
    held: list = []
    page.route(path, lambda r: held.append(r))
    return held


def reply(page, path, body, status=200, kind="application/json"):
    page.route(path, lambda r: r.fulfill(status=status, content_type=kind, body=body))


def events_view(page, base, key=data.MAPPING_KEY):
    page.goto(f"{base}/history/{key}")
    page.wait_for_selector("tr.history-session")
    page.click("[data-h-tab=events]")
    page.wait_for_selector("tr.h-ev")


def answer(events, last=None, **more) -> str:
    return json.dumps({"events": events, "next": None, "last": last, "complete": True,
                       "sessions": {}, **more})


def event(no) -> dict:
    return {"no": no, "ts": data.START + no * 10**9, "sid": 0, "type": "from_device",
            "dir": "from", "len": 3, "hex": "4f4e45", "text": f"E{no}"}


def open_form(page, mid):
    page.wait_for_selector(f"#m-{mid}-edit", state="attached")
    page.evaluate("id => document.getElementById(id).click()", f"m-{mid}-edit")
    page.wait_for_selector("#form-panel form[data-sections]")


def add_form(page):
    page.evaluate("() => document.getElementById('add-mapping').click()")
    page.wait_for_function("() => { const f = document.querySelector('#form-panel input[name=name]');"
                           " return f && f.value === ''; }")


def typed_path(page, prefix, path):
    """"Other device path…" of the Device field, and the path."""
    page.evaluate("""([p, path]) => {
        const s = document.querySelector(`#form-panel select[data-port-field="${p}port"]`);
        s.selectedIndex = [...s.options].findIndex(o => o.hasAttribute("data-port-other"));
        s.dispatchEvent(new Event("change", {bubbles: true}));
        const i = s.parentNode.querySelector("[data-port-typed]");
        i.value = path;
        i.dispatchEvent(new Event("input", {bubbles: true})); }""", [prefix, path])


# ---- the History tab -----------------------------------------------------------------

@check
def narrow_labels(page, base, bad):
    cells = """sel => { const r = document.querySelector(sel);
      const heads = [...r.closest("table").querySelectorAll("thead th")].map(h => h.textContent);
      return [...r.children].slice(1).map((td, i) => [heads[i + 1], td.getAttribute("data-label")]); }"""
    page.set_viewport_size({"width": 390, "height": 800})
    for lang in ("en", "tr"):
        page.goto(f"{base}/lang/{lang}?next=/history/{data.MAPPING_KEY}")
        for tab, row in (("sessions", "tr.history-session"), ("events", "tr.h-ev")):
            page.click(f"[data-h-tab={tab}]")
            page.wait_for_selector(row)
            wrong = [c for c in page.evaluate(cells, row) if c[0] != c[1]]
            if wrong:
                bad.append(f"{lang} {tab}: [heading, label] {wrong[:3]}")
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{base}/lang/en?next=/")


@check
def older_and_newer(page, base, bad):
    events_view(page, base)
    n = page.evaluate(ROWS)
    page.click("[data-h-newer]")
    if not until(page, "() => document.querySelector('[data-h-status]').textContent === 'No newer events.'", 5000) \
            or page.evaluate(ROWS) != n:
        bad.append(f"Newer on the newest page: {n} -> {page.evaluate(ROWS)} rows, {page.evaluate(STATUS)!r}")
    page.click("[data-h-older]")   # (all of them are shown)
    if not until(page, "() => document.querySelector('[data-h-status]').textContent === 'No older events.'", 5000) \
            or page.evaluate(ROWS) != n:
        bad.append(f"Older on the only page: {page.evaluate(ROWS)} rows, {page.evaluate(STATUS)!r}")
    page.fill("[data-h-filters] input[name=jump]", "2027-02-01T00:00")
    page.click("[data-h-jump]")
    if not until(page, "() => !document.querySelector('tr.h-ev')", 5000):
        bad.append("a jump past the last event shows events")
    page.click("[data-h-older]")
    if not until(page, "n => document.querySelectorAll('tr.h-ev').length === n", 5000, n):
        bad.append(f"Older after a jump past the last event: {page.evaluate(ROWS)} rows, not {n}")


@check
def late_events(page, base, bad):
    events_view(page, base)
    n, held = page.evaluate(ROWS), hold(page, "**/events?*q=nothing*")
    page.fill("[data-h-filters] input[name=q]", "nothing-like-this")
    page.click("[data-h-filters] button[type=submit]")
    wait(page, lambda: held)
    page.click("[data-h-filters] button[type=reset]")
    until(page, "() => / events$/.test(document.querySelector('[data-h-status]').textContent)")
    with page.expect_response("**/events?*q=nothing*"):
        held[0].fulfill(status=200, content_type="application/json", body=answer([]))
    page.wait_for_timeout(200)
    if page.evaluate(ROWS) != n:
        bad.append(f"a search's answer after Clear replaced the events: {page.evaluate(ROWS)} rows, not {n}")
    page.unroute("**/events?*q=nothing*")
    # Follow's answer after a filter was applied
    follow = hold(page, "**/events?*order=asc*")
    page.check("[data-h-follow]")
    if not wait(page, lambda: follow):
        bad.append("Follow asked nothing")
        return
    page.fill("[data-h-filters] input[name=q]", "nothing-like-this")
    page.click("[data-h-filters] button[type=submit]")
    until(page, "() => !document.querySelector('tr.h-ev')")
    with page.expect_response("**/events?*order=asc*"):
        follow[0].fulfill(status=200, content_type="application/json", body=answer([event(999)], 999))
    page.wait_for_timeout(200)
    if page.evaluate(ROWS):
        bad.append("Follow's late answer went into the filtered table")
    page.unroute("**/events?*order=asc*")


@check
def follow_filters(page, base, bad):
    """Filters typed but not applied; an answer that breaks off; Follow goes on after both."""
    events_view(page, base)
    asked = []

    def on(route):
        asked.append(route.request.url)
        route.fulfill(status=200, content_type="application/json", body=answer([], 60))
    page.route("**/events?*order=asc*", on)
    page.check("[data-h-follow]")
    wait(page, lambda: asked)
    page.fill("[data-h-filters] input[name=q]", "zzz")
    n = len(asked)
    wait(page, lambda: len(asked) >= n + 2)
    if any("q=zzz" in u for u in asked):
        bad.append("Follow asked with a text that was typed, not applied")
    page.click("[data-h-filters] button[type=submit]")
    wait(page, lambda: "q=zzz" in asked[-1])
    if "q=zzz" not in asked[-1]:
        bad.append("Follow doesn't use the filter applied")
    page.evaluate("""() => { const real = window.fetch; window.__broken = 0;
        window.fetch = function (url, o) {
          if (window.__broken || !String(url).includes("order=asc")) return real.apply(this, arguments);
          window.__broken = 1;
          return Promise.resolve(new Response(new ReadableStream({start(c) {
            c.enqueue(new TextEncoder().encode('{"events": [')); c.error(new TypeError("broken off")); }}),
            {status: 200, headers: {"Content-Type": "application/json"}})); }; }""")
    until(page, "() => window.__broken === 1")
    n = len(asked)
    if not wait(page, lambda: len(asked) > n, 6):
        bad.append("Follow stopped after an answer that broke off")
    page.unroute("**/events?*order=asc*")


@check
def sessions_once(page, base, bad):
    asked = []
    page.goto(f"{base}/history/{data.MAPPING_KEY}")
    page.wait_for_selector("tr.history-session")
    page.on("request", lambda r: "/events?" in r.url and asked.append(r.url))
    page.click("tr.history-session")
    page.wait_for_selector("tr.h-ev")
    page.wait_for_timeout(300)
    if len(asked) != 1 or "session=" not in asked[0]:
        bad.append(f"a click on a session asked for its events {len(asked)} times")
    page.goto(f"{base}/history/m-{MANY}")
    page.wait_for_selector("tr.history-session")
    held = hold(page, "**/sessions?*cursor=*")
    page.evaluate("() => { const b = document.querySelector('[data-h-sessions-more]'); b.click(); b.click(); }")
    wait(page, lambda: held)
    page.wait_for_timeout(200)
    for r in held:
        r.continue_()
    until(page, "() => document.querySelectorAll('tr.history-session').length > 100")
    page.wait_for_timeout(200)
    rows = page.evaluate("() => { const a = [...document.querySelectorAll('tr.history-session')]"
                         ".map(r => r.children[0].textContent); return [a.length, new Set(a).size]; }")
    if rows != [200, 200]:
        bad.append(f"More pressed twice: [rows, different sessions] {rows}")
    page.unroute("**/sessions?*cursor=*")
    page.click("[data-h-sessions-more]")
    if not until(page, "() => document.querySelectorAll('tr.history-session').length === 250"):
        bad.append("More after that doesn't bring the rest")


@check
def refused_filter(page, base, bad):
    events_view(page, base)
    page.fill("[data-h-filters] input[name=qhex]", "zz")
    page.click("[data-h-filters] button[type=submit]")
    until(page, "() => !document.querySelector('[data-h-notice]').hidden")
    if page.evaluate(STATUS) or not page.evaluate(NOTICE):
        bad.append(f"a refused filter: status {page.evaluate(STATUS)!r}, notice {page.evaluate(NOTICE)!r}")
    page.click("[data-h-filters] button[type=reset]")
    if not until(page, "() => document.querySelector('[data-h-notice]').hidden"):
        bad.append("the refusal stays after Clear")


@check
def wording(page, base, bad):
    for lang, gap, one in (("en", "not recorded: 12 bytes (the recording could not keep up)", "1 event"),
                           ("tr", "kaydedilmedi: 12 bayt (kayıt yetişemedi)", "1 olay")):
        page.goto(f"{base}/lang/{lang}?next=/history/{data.MAPPING_KEY}")
        page.wait_for_selector("tr.history-session")
        page.click("[data-h-tab=events]")
        page.wait_for_selector("tr.h-gap")
        got = page.evaluate("() => document.querySelector('tr.h-gap').children[4].textContent.trim()")
        if got != gap:
            bad.append(f"{lang} gap: {got!r}")
        reply(page, "**/events?*order=desc*", answer([event(1)], 1))
        page.click("[data-h-newest]")
        if not until(page, "t => document.querySelector('[data-h-status]').textContent === t", 5000, one):
            bad.append(f"{lang} one event: {page.evaluate(STATUS)!r}")
        page.unroute("**/events?*order=desc*")
        # All history: one hit, of a session that is still open
        reply(page, "**/api/history/search?*", json.dumps({"nodes": [], "sessions": [
            {"sid": 7, "node": "x", "node_name": "x", "node_kind": "self", "key": data.MAPPING_KEY,
             "label": "PLC-1", "line_kind": "mapping", "kind": "raw", "open": True, "opened": data.START}]}))
        page.goto(f"{base}/history")
        page.click("[data-ho-search] button[type=submit]")
        page.wait_for_selector("[data-ho-results] tr:not(.empty)")
        status = page.text_content("[data-ho-status]")
        moved = page.evaluate("() => document.querySelector('[data-ho-results] tr').lastElementChild.textContent")
        if status != {"en": "1 session", "tr": "1 oturum"}[lang]:
            bad.append(f"All history, {lang}, one hit: {status!r}")
        if moved != "—":
            bad.append(f"All history: an open session's In / Out is {moved!r}")
        page.unroute("**/api/history/search?*")
    page.goto(f"{base}/lang/en?next=/")


def deleted(done):
    def on(route):
        if route.request.method != "DELETE":
            route.continue_()
            return
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"key": data.MAPPING_KEY, "done": done}))
    return on


@check
def deletion_said(page, base, bad):
    """(the deletion's answers are made up: the history is used by the other checks)"""
    path = f"**/api/history/{data.MAPPING_KEY}"
    page.on("dialog", lambda d: d.accept())
    for done, text in (("cleared", "The history was cleared; recording goes on."),
                       ("deleted", "The history was deleted.")):
        events_view(page, base)
        page.route(path, deleted(done))
        if done == "deleted":   # (nothing is left to read)
            for part in ("events", "sessions"):
                reply(page, f"**/{part}?*", '{"error": "not_found"}', 404)
        page.evaluate("() => { document.querySelector('.history-admin').open = true;"
                      " document.querySelector('[data-h-delete]').click(); }")
        until(page, "() => !document.querySelector('[data-h-notice]').hidden")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        if page.evaluate(NOTICE) != text:
            bad.append(f"{done}: the notice is {page.evaluate(NOTICE)!r}")
        if done == "deleted" and page.evaluate(ROWS):
            bad.append("deleted: its events are still shown")
        page.unroute(path)
        if done == "deleted":
            page.unroute("**/events?*")
            page.unroute("**/sessions?*")


@check
def history_unreachable(page, base, bad):
    """The server gone, then back; the session ended (signed out in another tab)."""
    stale = "() => document.querySelector('[data-history]').classList.contains('stale')"
    events_view(page, base)
    page.check("[data-h-follow]")
    page.route("**/api/history/**", lambda r: r.abort())
    if not until(page, stale, 8000) or "be reached" not in page.evaluate(ALERT):
        bad.append(f"no server: not marked, or alert {page.evaluate(ALERT)!r}")
    page.unroute("**/api/history/**")
    if not until(page, f"() => !({stale})() && !document.getElementById('ui-alert').textContent.trim()", 8000):
        bad.append(f"the server is back: still marked, or alert {page.evaluate(ALERT)!r}")
    page.context.clear_cookies()
    if not until(page, stale, 8000) or "session has ended" not in page.evaluate(ALERT):
        bad.append(f"session ended: not marked, or alert {page.evaluate(ALERT)!r}")
    page.click("[data-h-newest]")
    page.wait_for_load_state("networkidle")
    if "unauthorized" in page.evaluate(NOTICE):
        bad.append(f"session ended: Newest says {page.evaluate(NOTICE)!r}")
    login(page, base)


# ---- the archive page ----------------------------------------------------------------

@check
def archive_refusals(page, base, bad):
    page.goto(f"{base}/settings/archive/{DEST}")
    page.wait_for_selector("[data-archive-test-form]")
    key = {"ok": False, "detail": "x", "host_key": "ssh-ed25519 AAAA", "fingerprint": "SHA256:x"}
    reply(page, f"**/{DEST}/test", json.dumps(key))
    reply(page, f"**/{DEST}/host-key", '{"error": "validation", "detail": "no such key"}', 400)
    page.evaluate("() => { window.__same = true; }")
    page.click(f"[data-archive-test='{DEST}']")
    page.click("[data-archive-row] [data-archive-result] button")
    if not until(page, "() => window.__same && document.getElementById('ui-alert').textContent.includes('no such key')", 5000):
        bad.append(f"a host key not saved: page kept {page.evaluate('() => !!window.__same')}, alert {page.evaluate(ALERT)!r}")
    page.unroute(f"**/{DEST}/test")
    page.unroute(f"**/{DEST}/host-key")
    page.goto(f"{base}/settings/archive/{DEST}")
    page.wait_for_function("() => document.querySelector('[data-archive-preview]').textContent")
    page.context.clear_cookies()
    page.click("[data-archive-test-form]")
    until(page, "() => !document.querySelector('[data-archive-test-form]').disabled")
    box = page.evaluate("() => { const b = document.querySelector('[data-archive-test-result]'); return b.hidden ? '' : b.textContent; }")
    if box or not page.evaluate(ALERT):
        bad.append(f"a Test that was refused: result {box!r}, alert {page.evaluate(ALERT)!r}")
    page.evaluate("() => { const t = document.querySelector('[data-archive-template]'); t.value += 'x';"
                  " t.dispatchEvent(new Event('input', {bubbles: true})); }")
    if not until(page, "() => document.getElementById('ui-alert').textContent.includes('session has ended')", 5000):
        bad.append(f"the preview, session ended: alert {page.evaluate(ALERT)!r}")
    if "unauthorized" in page.text_content("[data-archive-preview]"):
        bad.append("the preview says 'unauthorized'")
    login(page, base)


# ---- the dashboard -------------------------------------------------------------------

@check
def hidden_invalid(page, base, bad):
    page.goto(base + "/")
    posts = []
    page.route("**/api/mappings/save", lambda r: (posts.append(r.request.post_data or ""), r.fulfill(status=200, body="")))
    page.wait_for_selector("#add-mapping")
    add_form(page)
    page.fill("#form-panel input[name=name]", "pair")
    typed_path(page, "serial_", "/dev/uipg-a")
    page.select_option("#form-panel select[name=network_mode]", "client")
    page.select_option("#form-panel select[name=kind]", "serialbridge")
    typed_path(page, "serial_b_", "/dev/uipg-b")
    page.click("#form-panel button.primary[type=submit]")
    if not wait(page, lambda: posts, 4):
        bad.append("Mode client, then Serial-Serial: Create sends nothing")
        page.evaluate(CLEAN)
    # the field is there again, and asked for, once its block is
    page.goto(base + "/")
    add_form(page)
    page.select_option("#form-panel select[name=network_mode]", "client")
    page.select_option("#form-panel select[name=kind]", "serialbridge")
    page.select_option("#form-panel select[name=kind]", "net")
    if page.evaluate("() => document.querySelector('#form-panel [name=network_remote_port]').disabled"):
        bad.append("the Remote port shown again is disabled")
    page.evaluate(CLEAN)
    page.unroute("**/api/mappings/save")


@check
def points_editor(page, base, bad):
    for what in ("remove", "add"):
        page.goto(base + "/")
        open_form(page, GATEWAY)
        page.evaluate("() => { document.getElementById('mf-modbus').open = true; }")
        page.click("[data-points-mode]")
        page.click(f"[data-points-{what}] >> nth=0")
        if page.evaluate("() => document.querySelector('#form-panel form.mform').getAttribute('data-dirty')") != "1":
            bad.append(f"a point: {what} is no unsaved change")
        page.evaluate(CLEAN)
    page.goto(base + "/")
    posts = []
    page.route("**/api/mappings/save", lambda r: (posts.append(1), r.fulfill(status=200, body="")))
    open_form(page, GATEWAY)
    page.evaluate("() => { document.getElementById('mf-modbus').open = true; }")
    page.click("[data-points-mode]")
    page.fill(".point-row >> nth=0 >> [data-k=address]", "1.5")
    page.click("[data-points-mode]")
    page.fill("textarea[name=modbus_points]", '[{"name": "temp", "unit": 1, "fn": 3, "address": 1, "dtype": "uint16"}]')
    page.click("#form-panel button.primary[type=submit]")
    if not wait(page, lambda: posts, 4):
        bad.append("an address 1.5 corrected in the JSON: Apply sends nothing")
        page.evaluate(CLEAN)
    page.unroute("**/api/mappings/save")


@check
def sso_sign_out_box(page, base, bad):
    """Settings → SSO: signing the others out is ticked while the rules differ, as an account
    nobody is noted for exists; the box once used stays as it was set."""
    box, domains = "[name=oidc_sign_out]", "[name=oidc_allowed_domains]"

    def ticked(want, what):
        if page.is_checked(box) is not want:
            bad.append(f"{what}: {'not ' if want else ''}ticked")
    page.goto(base + "/settings")
    ticked(False, "at first")
    page.fill("[name=oidc_viewer_group]", "x")
    ticked(False, "another field changed")
    page.fill(domains, "example.com")
    ticked(True, "a domain typed")
    page.fill(domains, "")
    ticked(False, "taken back")
    page.fill("[name=oidc_required_claims]", "tid=1")
    ticked(True, "a claim typed")
    page.uncheck(box)
    page.fill(domains, "example.org")
    ticked(False, "unticked by hand")


@check
def late_panel(page, base, bad):
    asked, ok = [], [True]

    def on_dialog(d):
        asked.append(d.message)
        d.accept() if ok[0] else d.dismiss()
    page.on("dialog", on_dialog)
    form = f"**/api/mappings/{ALPHA}/form"
    refused = '<form class="mform"><div class="banner error">The port of &#34;a&amp;b&#34; is taken.</div></form>'
    for name, start in (("an Edit", False), ("a refused save", True)):
        page.goto(base + "/")
        path = "**/api/mappings/save" if start else form
        page.wait_for_selector(f"#m-{ALPHA}-edit", state="attached")
        if start:
            open_form(page, BETA)
            page.fill("#form-panel input[name=name]", "beta2")
        held = hold(page, path)
        if start:
            page.click("#form-panel button.primary[type=submit]")
        else:
            page.evaluate("id => document.getElementById(id).click()", f"m-{ALPHA}-edit")
        wait(page, lambda h=held: bool(h))
        add_form(page)
        page.fill("#form-panel input[name=name]", "typed")
        asked.clear()
        with page.expect_response(path):
            if start:
                held[0].fulfill(status=400, content_type="text/html; charset=utf-8", body=refused)
            else:
                held[0].continue_()
        page.wait_for_timeout(300)
        if page.evaluate(NAME) != "typed":
            bad.append(f"the late answer of {name} replaced the form opened since (asked: {len(asked)})")
        elif start and 'The port of "a&b" is taken.' not in page.evaluate(ALERT):
            bad.append(f"a save refused late is not said: {page.evaluate(ALERT)!r}")
        page.unroute(path)
        page.evaluate(CLEAN)
    # the newest request, but the open form was typed in after it was sent: asked first
    page.goto(base + "/")
    page.wait_for_selector(f"#m-{ALPHA}-edit", state="attached")
    for keep in (True, False):
        add_form(page)
        held = hold(page, form)
        page.evaluate("id => document.getElementById(id).click()", f"m-{ALPHA}-edit")
        wait(page, lambda h=held: bool(h))
        page.fill("#form-panel input[name=name]", "typed")
        asked.clear()
        ok[0] = not keep
        with page.expect_response(form):
            held[0].continue_()
        until(page, "v => document.querySelector('#form-panel input[name=name]').value === v", 3000,
              "typed" if keep else "alpha")
        page.wait_for_timeout(200)
        got = page.evaluate(NAME)
        if len(asked) != 1 or got != ("typed" if keep else "alpha"):
            bad.append(f"typed after an Edit was asked for, {'Cancel' if keep else 'OK'}: asked {len(asked)}, name {got!r}")
        ok[0] = True
        page.unroute(form)
        page.evaluate(CLEAN)


@check
def save_beside_failed_edit(page, base, bad):
    """A save that works closes its form, also when another row's Edit was asked for (and
    refused) while it ran."""
    page.goto(base + "/")
    page.wait_for_selector(f"#m-{ALPHA}-edit", state="attached")
    open_form(page, BETA)
    page.fill("#form-panel input[name=name]", "beta2")
    held = hold(page, "**/api/mappings/save")
    page.click("#form-panel button.primary[type=submit]")
    wait(page, lambda: bool(held))
    path = f"**/api/mappings/{ALPHA}/form"
    page.once("dialog", lambda d: d.accept())
    reply(page, path, "No such mapping.", 404, "text/plain")
    page.evaluate("id => document.getElementById(id).click()", f"m-{ALPHA}-edit")
    until(page, "() => document.getElementById('ui-alert').textContent.trim()")
    with page.expect_response("**/api/mappings/save"):
        held[0].fulfill(status=200, content_type="text/html; charset=utf-8", body="")
    if not until(page, "() => !document.querySelector('#form-panel form.mform')", 3000):
        bad.append("a save that worked left its form open after another row's failed Edit")
    page.unroute(path)
    page.unroute("**/api/mappings/save")
    page.evaluate(CLEAN)


@check
def old_csrf_token(page, base, bad):
    """A script's call with a token the browser no longer has: made again with the current
    one, which the page and its forms take."""
    page.goto(base + "/")
    page.wait_for_selector("#sum-problem")
    got = page.evaluate("""async base => {
        const meta = document.querySelector('meta[name="csrf-token"]'), was = meta.content;
        meta.setAttribute("content", "old");
        const r = await csrfFetch(base + "/api/can/buses", {method: "POST", credentials: "same-origin",
          headers: {"X-CSRF-Token": "old", "Content-Type": "application/json"}, body: "[]"});
        return [r.status, meta.content === was]; }""", base)
    if got[0] == 403 or not got[1]:
        bad.append(f"a call with an old CSRF token: (status, page has the new one) {got}")


@check
def console_stays(page, base, bad):
    page.goto(base + "/")
    page.wait_for_selector(f"#m-{ALPHA}-console")
    page.evaluate("id => document.getElementById(id).click()", f"m-{ALPHA}-console")
    page.wait_for_selector("#term .xterm-screen")
    path = f"**/api/mappings/{BETA}/form"
    reply(page, path, "No such mapping.", 404, "text/plain")
    page.evaluate("id => document.getElementById(id).click()", f"m-{BETA}-edit")
    until(page, "() => document.getElementById('ui-alert').textContent.trim()")
    if not page.evaluate("() => !!document.getElementById('term')._term"):
        bad.append("another row's failed Edit closed the console")
    page.unroute(path)
    open_form(page, BETA)   # (one that works replaces it)


@check
def summary_press(page, base, bad):
    page.goto(base + "/")
    page.wait_for_selector("#sum-problem")
    page.evaluate("""() => { window.__polls = 0;
        document.addEventListener("htmx:afterRequest", e => {
          if (e.detail.xhr.status === 200 && (e.detail.requestConfig.path || "").includes("/api/status")) window.__polls++; }); }""")
    box = page.locator("#sum-problem").bounding_box()
    page.mouse.move(box["x"] + 8, box["y"] + 8)
    page.mouse.down()
    # (without its hash the table is sent whole, as when it changed)
    page.evaluate("() => { document.getElementById('mappings').removeAttribute('data-hash'); }")
    came = until(page, "() => window.__polls > 0", 10000)
    page.mouse.up()
    page.wait_for_timeout(100)
    if not came or page.input_value("[data-filter-state]") != "problem":
        bad.append(f"a press on a count across a refresh (came: {came}): filter {page.input_value('[data-filter-state]')!r}")
    page.select_option("[data-filter-state]", "")


@check
def no_answer(page, base, bad):
    page.goto(base + "/")
    page.wait_for_selector("#sum-problem")
    chip = """() => { let c = document.getElementById("uipg-chip");
        if (!c) { c = document.createElement("span"); c.id = "uipg-chip"; c.className = "peer";
          c.setAttribute("data-since", String(Date.now() / 1000 - 100)); c.title = "connected 1s · said why";
          c.innerHTML = '<span class="dur">1s</span>'; document.getElementById("mappings").appendChild(c); }
        return [c.textContent, c.title]; }"""
    held = hold(page, "**/api/status*")
    wait(page, lambda: held)
    page.evaluate(chip)
    until(page, "() => document.getElementById('uipg-chip').textContent !== '1s'")
    text, title = page.evaluate(chip)
    if title != f"connected {text} · said why":
        bad.append(f"a client's title after a second: {title!r}")
    page.unroute("**/api/status*")
    page.goto(base + "/")
    page.wait_for_selector("#sum-problem")
    page.evaluate("() => { window.NO_ANSWER_MS = 1000; }")
    page.evaluate(chip)
    held = hold(page, "**/api/status*")
    if not until(page, "() => document.getElementById('mappings').classList.contains('stale')", 10000):
        bad.append(f"no answer: the table is not marked (refreshes sent: {len(held)})")
    elif "be reached" not in page.evaluate(ALERT):
        bad.append(f"no answer: alert {page.evaluate(ALERT)!r}")
    else:
        was = page.evaluate(chip)[0]
        page.wait_for_timeout(2200)
        if page.evaluate(chip)[0] != was:
            bad.append("no answer: the connection times go on")
    page.unroute("**/api/status*")
    if not until(page, "() => !document.getElementById('mappings').classList.contains('stale')", 10000):
        bad.append("the answers are back: still marked")


# ---- the run -------------------------------------------------------------------------

def login(page, base):
    page.goto(f"{base}/lang/en?next=/login")
    page.fill("input[name=username]", "admin")
    page.fill("input[name=password]", PASSWORD)
    page.click("form[action$='/login'] button[type=submit]")
    page.wait_for_url(f"{base}/")


def main(only=()):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return skip("Playwright is not installed")
    tmp = tempfile.mkdtemp(prefix="uipages_")
    bad = []
    try:
        build_history(os.path.join(tmp, "history"))
        with Server(config(), data_dir=tmp) as srv, sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as e:  # browser binary not downloaded
                return skip(f"Playwright's Chromium is not available ({type(e).__name__})")
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            login(page, srv.base)
            page.close()
            for fn in CHECKS:
                name = fn.__name__
                if only and name not in only:
                    continue
                page, mine = ctx.new_page(), []
                page.on("pageerror", lambda e, m=mine: m.append(f"page error: {str(e)[:200]}"))
                try:
                    fn(page, srv.base, mine)
                except Exception as e:
                    mine.append(f"{type(e).__name__}: {str(e)[:300]}")
                    ctx.clear_cookies()   # (a check may have ended the session)
                    login(page, srv.base)
                page.unroute_all(behavior="ignoreErrors")
                page.close()
                print(f"{name}: " + ("OK" if not mine else "; ".join(mine)), flush=True)
                bad += [f"{name}: {m}" for m in mine]
            browser.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert not bad, "UI pages:\n  " + "\n  ".join(bad)
    print(f"\nPASS: the pages' scripts with late, failed and missing answers "
          f"({time.monotonic() - t0:.0f} s)")


if __name__ == "__main__":
    t0 = time.monotonic()
    main(sys.argv[1:])
