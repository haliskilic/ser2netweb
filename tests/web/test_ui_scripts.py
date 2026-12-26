"""What the scripts of the console's commands panel, the bootloader pages and a CAN bus's page
do with answers, in a real browser (opt-in like tests/web/test_ui_layout.py) and the app in
this process (tests/_app_page.py: no server, any answer can be changed or held back):

  * console-commands.js: a hex step can be made; a text of several lines survives its editor;
    a pasted CSV fills the table and Start does not run before it did; a bulk run is followed
    past a failed poll, two runs each in a block; the jobs' list is drawn again only when a
    job changed, not under a pressed pointer, and keeps the focus; choices typed before the
    kind; a late library of another console is dropped; reasons and counts in words;
  * app.js (3.13.0): the device's earlier output drawn when a console opens, its terminal
    queries never answered, before the live data;
  * bootenv.js: jobs, bulk runs and the jobs' list are followed past a failed poll; Start works
    again after a refusal; refusals are said; a profile's lines that are no name=value;
  * can-record.js: a list after a failed poll, live regions left alone, timelines switched
    during a poll, opened at and kept to the newest items, a deletion's reason, the python-can
    note, an endless replay's counts;
  * can.js / can-tools.js: the changed bytes' fade with few layouts, CAN FD switched on, whole
    numbers with an exponent, jobs that are gone;
  * can-signals.js: value names that repeat or name a few values only, a start value outside
    the range, big whole numbers, the simulation's emptied and refused fields, the messages of
    a bus started later;
  * can-trace.js: the list after its oldest frames went, the table of identifiers bounded;
  * aitokens.js: "Read" stays on "Yes" while an assistant token has any other right.

Opt-in: needs `pip install playwright && python -m playwright install chromium`. Skipped when
Playwright or its browser is missing, unless SER2NETWEB_UI_TESTS=1.

Run: python3 tests/web/test_ui_scripts.py [part of a check's name]
"""
import asyncio
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._app_page import BASE, app_page

from ser2netweb import envvars

REQUIRED = envvars.get("SER2NETWEB_UI_TESTS") == "1"
BAD = (502, "<html>bad gateway</html>")
BUS, OTHER, LATE = "uiscriptbus1", "uiscriptbus2", "uiscriptbus3"
API = f"/api/can/buses/{BUS}"
DBC = '''VERSION ""

NS_ :

BS_:

BU_: ECU DUT

BO_ 768 Shift: 2 ECU
 SG_ Lever : 0|4@1+ (1,0) [0|15] "" DUT
 SG_ Lamp : 4|1@1+ (1,0) [0|1] "" DUT

BO_ 769 Motor: 8 ECU
 SG_ Rpm : 0|16@1+ (0.25,0) [0|16383.75] "rpm" DUT
 SG_ Temp : 16|8@1+ (1,-40) [-40|215] "degC" DUT
 SG_ Km : 32|32@1+ (1,0) [0|4294967295] "km" DUT

BO_ 1025 Sna: 4 ECU
 SG_ Torque : 0|8@1+ (0.4,0) [0|100] "%" DUT
 SG_ Speed : 8|16@1+ (1,0) [0|60000] "rpm" DUT

BA_DEF_ BO_  "GenMsgCycleTime" INT 0 65535;
BA_DEF_ SG_  "GenSigStartValue" INT 0 65535;
BA_DEF_DEF_  "GenMsgCycleTime" 0;
BA_DEF_DEF_  "GenSigStartValue" 0;
BA_ "GenMsgCycleTime" BO_ 769 200;
BA_ "GenSigStartValue" SG_ 769 Temp 65;
BA_ "GenSigStartValue" SG_ 1025 Torque 255;
VAL_ 768 Lever 0 "P" 1 "R" 2 "N" 3 "D" 13 "reserved" 14 "reserved" 15 "SNA" ;
VAL_ 768 Lamp 0 "Off" 1 "On" ;
VAL_ 769 Rpm 65535 "SNA" 65534 "Error" ;
VAL_ 769 Temp 255 "SNA" ;
VAL_ 1025 Torque 254 "SNA" 255 "SNA" ;
'''


def mapping(mid, port):
    return {"id": mid, "name": mid, "enabled": False, "serial": {"port": "/dev/none"},
            "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": port}}


def bus(bid, name, channel, **kw):
    return {"id": bid, "name": name, "adapter": {"backend": "sim", "channel": channel},
            "bus": {"bitrate": 500000, "listen_only": False}, "tx": {"enabled": True}, **kw}


BOARDS = {
    # fixed port: both mappings are disabled (mapping()): they never listen
    "mappings": [mapping("board1", 40001), mapping("board2", 40002)],
    "bootenv": {"profiles": {"lab": {"vars": {"ipaddr": "{ip}"}, "params": [{"name": "ip", "kind": "ipv4"}]},
                             "lab2": {"vars": {"bootdelay": "3"}}},
                "mappings": {"board1": {"profile": "lab2", "mode": "merge"}},
                "boards": {"board1": {"type": "uboot"}, "board2": {"type": "uboot"}}}}


def buses(channel):
    return {"can_buses": [bus(BUS, "bench", channel), bus(OTHER, "other", channel),
                          bus(LATE, "late", channel + "-late", enabled=False)]}


def fixed(status, body):
    async def answer(req, path):
        return status, body
    return answer


def sequence_of(*answers):
    """An answer per call, the last one for all the later ones; .n counts the calls."""
    async def answer(req, path):
        answer.n += 1
        return answers[min(answer.n, len(answers)) - 1]
    answer.n = 0
    return answer


async def console(w, mid="board1", bootloader=False):
    await w.page.goto(BASE + "/")
    await show_console(w, mid, bootloader)


async def show_console(w, mid, bootloader=False):
    await w.page.evaluate("([m, b]) => { htmx.ajax('GET', `/api/mappings/${m}/console-view${b}`, "
                          "{target: '#form-panel', swap: 'innerHTML'}); }",
                          [mid, "?bootloader=1" if bootloader else ""])
    await w.page.wait_for_selector(f"#console-cmds[data-mapping={mid}] .cmds-joblist > *",
                                   state="attached")


def job(jid="j1", state="running", **kw):
    return {"id": jid, "kind": "sequence", "mapping": "board1", "mapping_name": "board1",
            "title": f"title {jid}", "item": "i", "state": state, "started": 1.0, "step": 0,
            "steps_total": 2, "discarded": {}, "result": {}, **kw}


# ------------------------------------------------------------ console-commands.js
async def console_editor(w):
    pane = w.page.locator("#cmds-pane")
    save = pane.locator("button:text-is('Save')")

    async def stored(name):
        _st, lib = await w.call("GET", "/api/console/library?mapping=board1")
        return next((i for lv in ("mapping", "personal", "shared") for i in lib.get(lv, [])
                     if i["name"] == name), None)

    async def saved():
        await save.click()
        assert await w.until("() => document.querySelector('#cmds-pane').hidden", ms=8000), \
            await pane.locator("p.err").last.text_content()
    await console(w)
    # a hex step
    await w.page.click("[data-cmd-new]")
    await pane.locator("select").nth(0).select_option("sequence")
    await pane.locator("input[maxlength='64']").first.fill("hexseq")
    await pane.locator("button:text-is('Add a step')").click()
    mode = pane.locator(".cmds-steprows li select").nth(1)
    await mode.select_option("hex")
    assert await mode.input_value() == "hex", await mode.input_value()
    await pane.locator(".cmds-steprows li .cmds-grow").fill("DE AD BE EF")
    await saved()
    assert (await stored("hexseq"))["steps"] == [{"type": "send", "hex": "DE AD BE EF"}], await stored("hexseq")
    # texts of several lines: renamed, and a step edited
    for body in ({"kind": "command", "name": "two", "text": "setenv a 1\nsaveenv"},
                 {"kind": "sequence", "name": "steps", "steps": [{"type": "send", "text": "one\ntwo"}]}):
        st, got = await w.call("POST", "/api/console/library", {"level": "mapping", "mapping": "board1", **body})
        assert st == 201, got
    await console(w)
    await w.page.locator(".cmd-item:has(button:text-is('two')) .cmd-edit").click()
    await pane.locator("input[maxlength='64']").first.fill("two renamed")
    await saved()
    assert (await stored("two renamed"))["text"] == "setenv a 1\nsaveenv", await stored("two renamed")
    await w.page.locator(".cmd-item:has(button:text-is('steps')) .cmd-edit").click()
    field = pane.locator(".cmds-steprows li .cmds-grow")
    await field.press("Control+End")
    await field.press("!")
    await saved()
    assert (await stored("steps"))["steps"][0]["text"] == "one\ntwo!", await stored("steps")
    # choices typed before the kind
    await w.page.click("[data-cmd-new]")
    await pane.locator("select").nth(0).select_option("sequence")
    await pane.locator("input[maxlength='64']").first.fill("choices")
    await pane.locator("button:text-is('Add a parameter')").click()
    row = pane.locator(".cmds-row").first
    await row.locator("input").nth(0).fill("speed")
    await row.locator("input").nth(3).fill("9600, 115200")
    await row.locator("select").select_option("choice")
    await pane.locator("button:text-is('Add a step')").click()
    await pane.locator(".cmds-steprows li .cmds-grow").fill("baud {speed}")
    await saved()
    assert (await stored("choices"))["params"][0]["choices"] == ["9600", "115200"], await stored("choices")


async def console_bulk(w):
    page, pane = w.page, w.page.locator("#cmds-pane")
    st, got = await w.call("POST", "/api/console/library", {
        "level": "shared", "kind": "sequence", "name": "set ip",
        "params": [{"name": "ip", "kind": "ipv4", "default": "192.168.1.1"}],
        "steps": [{"type": "send", "text": "setenv ipaddr {ip}"}]})
    assert st == 201, got
    runs, polls, done = [], [], set()

    async def run(req, path):
        runs.append(json.loads(req.post_data)["targets"])
        return 202, {"bulk": {"id": f"b{len(runs)}"}}

    async def bulk(req, path):
        b = path.rsplit("/", 1)[1]
        polls.append(b)
        if b == "b1" and polls.count(b) == 2:
            return BAD
        s = "done" if b in done else "running"
        return 200, {"id": b, "state": s, "jobs": [
            job(b + t["mapping"], s, mapping_name=t["mapping"], result={"state": "done"} if s == "done" else {})
            for t in runs[int(b[1:]) - 1]]}
    w.on("GET", r"/api/console/mappings$", fixed(200, {"mappings": [
        {"id": m, "name": m, "supported": True, "reason": ""} for m in ("board1", "board2")]}))
    w.on("POST", r"/api/console/run$", run)
    w.on("GET", r"/api/console/bulks/", bulk)
    w.on("POST", r"/api/console/bulks/b1/stop$", fixed(403, {"detail": "no more an operator"}))
    await console(w)
    await page.wait_for_selector(".cmds-group[data-level=shared] .cmd-item")
    await page.click("[data-cmd-bulk]")
    await page.wait_for_selector("#cmds-pane .cmds-maps input:checked")
    # a CSV in its field and not in the table: Start fills the table first
    csv, start = pane.locator("textarea"), pane.locator(".btn-group button:text-is('Start')")
    await csv.fill("mapping,ip\nboard2,10.0.0.22\n")
    await start.click()
    assert await w.until("() => /10.0.0.22/.test([...document.querySelectorAll('.cmds-bulk input')].map(i => i.value))"), \
        f"the CSV is not in the table; runs: {runs}"
    assert not runs and "check it" in await pane.locator("p.err").first.text_content(), runs
    await start.click()
    assert await w.wait(lambda: runs), "Start after the CSV filled the table did nothing"
    assert runs[0] == [{"mapping": "board2", "params": {"ip": "10.0.0.22"}}], runs
    # a paste fills the table by itself
    await csv.evaluate("e => { e.value = 'mapping,ip\\nboard1,10.0.0.11\\n'; e.dispatchEvent(new Event('paste')); }")
    assert await w.until("() => /10.0.0.11/.test([...document.querySelectorAll('.cmds-bulk input')].map(i => i.value))"), \
        "a pasted CSV did not fill the table"
    # the first run's second poll failed: it is followed all the same; Stop all's refusal is said
    assert await w.wait(lambda: polls.count("b1") >= 3), f"polls after a failed one: {polls}"
    await pane.locator("#cmds-bulk-b1-stop").click()
    assert await w.until("() => /no more an operator/.test(document.querySelector('.cmds-results').textContent)", ms=5000), \
        "Stop all's refusal is not said"
    # a second run from the same pane: both are shown, and stay
    await start.click()
    assert await w.wait(lambda: polls.count("b2") >= 2 and len(runs) == 2), (runs, polls)
    first_cells = "() => [...document.querySelectorAll('.cmds-results tbody tr td:first-child')].map(t => t.textContent).join()"
    seen = set()
    for _ in range(30):
        seen.add(await page.evaluate(first_cells))
        await page.wait_for_timeout(100)
    assert seen == {"board1,board2"}, seen
    done.update(("b1", "b2"))
    assert await w.until("() => document.querySelectorAll('.cmds-results .state-job-done').length === 2"), \
        "the runs' end is not shown"
    # the pane closed: no more polls
    await pane.locator("button:text-is('Close')").click()


async def console_jobs(w):
    page = w.page
    now = [job()]
    stops = []

    async def jobs(req, path):
        return 200, {"jobs": now}

    async def stop(req, path):
        stops.append(path)
        return 200, {}
    w.on("GET", r"/api/console/jobs\?", jobs)
    w.on("GET", r"/api/console/jobs/j1\?", fixed(200, {**job(), "result": {"steps": [{"state": "ok", "shown": "send x"}]}}))
    w.on("POST", r"/api/console/jobs/j1/stop", stop)

    async def polled(n=2):
        start = w.count("GET", r"/api/console/jobs\?")
        assert await w.wait(lambda: w.count("GET", r"/api/console/jobs\?") >= start + n), "no polls"
        await page.wait_for_timeout(100)
    await console(w)
    button = page.locator(".cmd-job button:text-is('Stop')")
    await button.wait_for()
    # nothing changed: the list (a live region) is left alone; the focus stays
    await page.evaluate("""() => { window.__drawn = 0; const box = document.querySelector('.cmds-joblist');
        new MutationObserver(() => window.__drawn++).observe(box, {childList: true, subtree: true}); }""")
    await button.focus()
    await polled()
    assert await page.evaluate("() => [window.__drawn, document.activeElement.textContent]") == [0, "Stop"]
    # a job that changed: drawn again, the focus on the same button
    now = [job(step=1)]
    assert await w.until("() => /step 2 of 2/.test(document.querySelector('.cmds-joblist').textContent)")
    assert await page.evaluate("() => document.activeElement.textContent") == "Stop", "the focus is lost"
    # pressed across changes: kept until the release, which acts
    box = await button.bounding_box()
    await page.mouse.move(box["x"] + 9, box["y"] + 9)
    await page.mouse.down()
    now = [job(step=0)]
    await polled()
    await page.mouse.up()
    assert await w.wait(lambda: stops, 3), "Stop pressed across a refresh did nothing"
    # Details opens at once, and closes
    await page.click(".cmd-job button:text-is('Details')")
    await page.wait_for_selector(".cmd-job-detail li")
    await page.click(".cmd-job button:text-is('Details')")
    await page.wait_for_selector(".cmd-job-detail", state="detached")
    # words for one, and for the bootloader's jobs, which this list shows too
    now = [job("j2", "done", kind="repeat", progress={"sent": 1}, result={"state": "done"}),
           job("j3", "failed", kind="bootenv", result={"state": "failed", "reason": "precheck"})]
    assert await w.until("() => document.querySelectorAll('.cmd-job').length === 2")
    said = await page.evaluate("() => [...document.querySelectorAll('.cmd-job .sub')].map(x => x.textContent)")
    assert said == ["sent 1 time", "a check before writing stopped it: nothing was written"], said


# a WebSocket the test feeds: what it was opened with and what was sent on it
SOCKET_JS = """() => { window.__socks = [];
  window.WebSocket = class { constructor(url) { this.url = url; this.sent = []; this.readyState = 1;
      window.__socks.push(this); setTimeout(() => this.onopen && this.onopen(), 0); }
    send(d) { this.sent.push(d); } close() { this.readyState = 3; }
    text(o) { this.onmessage({data: JSON.stringify(o)}); }
    bytes(s) { this.onmessage({data: new TextEncoder().encode(s).buffer}); } }; }"""
SCREEN_JS = """() => { const b = document.getElementById('term')._term.buffer.active, out = [];
  for (let i = 0; i < b.length; i++) out.push(b.getLine(i).translateToString(true));
  return out.join('\\n').trimEnd(); }"""


async def console_replay(w):
    """(3.13.0) The device's last output drawn when a console opens: before the live data and
    marked, the terminal queries in it never answered, what it left switched on put back."""
    page = w.page
    await page.goto(BASE + "/")
    await page.evaluate(SOCKET_JS)
    await show_console(w, "board1")
    assert await w.until("() => window.__socks.length === 1")
    assert (await page.evaluate("() => __socks[0].url")).endswith("/console?v=2&replay=1")
    # all in one go, as a fast server sends it: a query in the earlier output, one after it;
    # a colour, the alternate screen, a hidden cursor and half an escape sequence left on
    await page.evaluate("""() => { const s = __socks[0], t = Date.now() / 1000;
        s.text({replay: 99, since: t - 60, until: t - 5});
        s.bytes("boot ok\\r\\n\\x1b[c\\x1b[6n\\x1b[31mkernel panic\\r\\n\\x1b[?25l\\x1b[?1000h\\x1b[?1h\\x1b[?1049hfull screen\\x1b[3");
        s.bytes("live one\\r\\n"); s.bytes("\\x1b[c"); s.bytes("live two"); }""")
    assert await w.until("() => __socks[0].sent.length > 0"), "a live query is not answered"
    text = await page.evaluate(SCREEN_JS)
    lines = [ln for ln in text.split("\n") if ln.strip()]
    assert re.match(r"\[earlier output: .+ to .+\]$", lines[0]), lines
    assert lines[1:] == ["boot ok", "kernel panic", "[live from here]", "live one", "live two"], lines
    sent = await page.evaluate("() => __socks[0].sent")
    assert len(sent) == 1 and sent[0].startswith("\x1b[?"), f"the earlier output was answered: {sent}"
    state = await page.evaluate("""() => { const t = document.getElementById('term')._term, m = t.modes;
        const b = t.buffer.active, y = b.baseY + b.cursorY;
        return [b.type, m.mouseTrackingMode, m.applicationCursorKeysMode, t.options.disableStdin,
                b.getLine(y).getCell(0).isFgDefault()]; }""")
    assert state == ["normal", "none", False, False, True], state
    # the hex view asks for none; back to text: asked for again
    await page.click("[data-term-mode]")
    await page.click("[data-term-mode]")
    urls = await page.evaluate("() => __socks.slice(1).map(s => s.url.split('/').pop())")
    assert urls == ["traffic?v=2", "console?v=2&replay=1"], urls
    # no earlier output: nothing is said of it
    await page.evaluate("() => __socks[2].bytes('hello')")
    assert await w.until("() => /hello/.test((" + SCREEN_JS + ")())")
    assert await page.evaluate(SCREEN_JS) == "hello"


LINES = """<button type="button" role="menuitemcheckbox" tabindex="-1" class="menu-item" id="console-line-dtr"
  aria-checked="{0}" hx-post="/api/mappings/board1/lines" hx-vals='{{"dtr": "off"}}' hx-target="#console-lines-menu">DTR: x</button>
  <button type="button" role="menuitem" tabindex="-1" class="menu-item" id="console-line-action-0" name="action" value="Reset"
  hx-post="/api/mappings/board1/lines" hx-target="#console-lines-menu" hx-confirm="Play?">Reset</button>"""


async def console_lines(w):
    """(3.13.0) The console's DTR / RTS menu, the line actions of the mapping's form (an
    example fills a new row) and a sequence's line step."""
    page, posted = w.page, []

    async def lines(req, path):
        if req.method == "POST":
            posted.append(req.post_data)
        return 200, LINES.format("true" if len(posted) < 2 else "false")
    w.on("GET", r"/api/mappings/board1/lines$", lines)
    w.on("POST", r"/api/mappings/board1/lines$", lines)
    await console(w)
    assert await page.locator("#console-lines-menu button").first.is_disabled(), "a closed port's DTR"
    await page.focus("#console-lines")
    await page.keyboard.press("Enter")
    # opened and read anew: the items answered are there, the focus on one of them
    assert await w.until("() => document.activeElement.id === 'console-line-action-0' || document.activeElement.id === 'console-line-dtr'"), \
        await page.evaluate("() => document.activeElement.outerHTML.slice(0, 200)")
    await page.click("#console-line-dtr")
    assert await w.wait(lambda: posted == ["dtr=off"]), posted
    assert await w.until("() => document.getElementById('console-lines-menu').hidden")
    asked = w.dialogs
    await page.click("#console-lines")
    await page.click("#console-line-action-0")
    assert await w.wait(lambda: posted[1:] == ["action=Reset"]) and asked == ["Play?"], (posted, asked)
    # the BREAK menu: read anew as well, a SysRq key that restarts asks first
    breaks = []

    async def brk(req, path):
        breaks.append(req.post_data)
        return 204, ""
    w.on("POST", r"/api/mappings/board1/break$", brk)
    await page.click("#console-break-more")
    await page.click("#console-break-sysrq-b")
    assert await w.wait(lambda: breaks == ["how=sysrq&key=b"]) and "SysRq" in asked[1], (breaks, asked)
    await page.click("#console-break-more")
    await page.click("#console-break-long")
    assert await w.wait(lambda: breaks[1:] == ["how=long"]), breaks
    # a sequence's step: the mapping's action, or steps of its own
    pane = page.locator("#cmds-pane")
    await page.click("[data-cmd-new]")
    await pane.locator("select").nth(0).select_option("sequence")
    await pane.locator("input[maxlength='64']").first.fill("lineseq")
    for _ in range(2):
        await pane.locator("button:text-is('Add a step')").click()
    row = pane.locator(".cmds-steprows li")
    await row.nth(0).locator("select").first.select_option("line")
    await row.nth(0).locator(".cmds-grow").fill("Reset")
    await row.nth(1).locator("select").first.select_option("line")
    await row.nth(1).locator("select").nth(1).select_option("set")
    await row.nth(1).locator(".cmds-grow").fill("rts on,5 ms,rts off")
    await pane.locator("button:text-is('Save')").click()
    assert await w.until("() => document.querySelector('#cmds-pane').hidden", ms=8000), \
        await pane.locator("p.err").last.text_content()
    _st, lib = await w.call("GET", "/api/console/library?mapping=board1")
    steps = next(i["steps"] for lv in ("mapping", "personal", "shared") for i in lib.get(lv, []) if i["name"] == "lineseq")
    assert steps == [{"type": "line", "action": "Reset"}, {"type": "line", "set": "rts on, 5 ms, rts off"}], steps
    # the form: an example, an own one, one removed; saved
    await page.evaluate("() => { htmx.ajax('GET', '/api/mappings/board1/form', {target: '#form-panel', swap: 'innerHTML'}); }")
    box = page.locator("[data-prefix=opt_la]")
    await page.locator("#mf-data > summary").click()
    await box.locator("[data-cr-preset]").select_option(label="ESP32 reset")
    for _ in range(2):
        await box.locator("[data-cr-add]").click()
    await box.locator("[data-cr-preset]").select_option("")
    await box.locator("[data-cr-add]").click()
    rows = box.locator("[data-cr-rows] [data-cr-row]")
    assert await rows.nth(0).locator("[data-cr=name]").input_value() == "ESP32 reset"
    assert await rows.nth(2).locator("[data-cr=name]").input_value() == ""
    await rows.nth(2).locator("[data-cr=name]").fill("Mine")
    await rows.nth(2).locator("[data-cr=steps]").fill("dtr on")
    await rows.nth(2).locator("[data-cr=confirm]").uncheck()
    await rows.nth(1).locator("[data-cr-remove]").click()
    names = "() => [...document.querySelectorAll('[data-prefix=opt_la] [data-cr-rows] input')].map(i => i.name).join()"
    assert await page.evaluate(names) == ("opt_la0_name,opt_la0_steps,opt_la0_confirm,"
                                          "opt_la1_name,opt_la1_steps,opt_la1_confirm"), await page.evaluate(names)
    await page.locator("#form-panel form.mform button[type=submit]").first.click()
    assert await w.until("() => !document.querySelector('#form-panel form.mform')", ms=8000), \
        await page.locator("#form-panel").inner_text()
    _st, html = await w.call("GET", "/api/mappings/board1/form")
    assert re.findall(r'name="opt_la\d_(?:name|steps)" value="([^"]*)"', html) == [
        "ESP32 reset", "dtr off, rts on, 100 ms, rts off", "Mine", "dtr on"], html[:300]


async def history_marks(w):
    """(3.13.0) A mark set from the console and the History tab, shown among the events, and
    its time put into the filters."""
    page = w.page
    await w.app.state.history.start()
    try:
        await console(w)

        w.reply = "test 12 <b>"
        await page.click("#console-mark")
        assert await w.until("() => /The mark “test 12 <b>” was set/.test(document.body.textContent)", ms=5000), \
            await page.evaluate("() => [...document.querySelectorAll('[role=alert], [role=status], [aria-live]')].map(e => e.textContent).join(' / ')")
        await page.goto(BASE + "/history/m-board1")
        await page.click("[data-h-tab=events]")
        row = page.locator("tr.h-marked")
        await row.first.wait_for()
        assert "mark: test 12 <b>" in await row.first.text_content(), await row.first.text_content()
        w.reply = "second"
        await page.click("[data-history-mark]")
        assert await w.until("() => document.querySelectorAll('tr.h-marked').length === 2"), "not shown at once"
        texts = [t for t in await row.all_text_contents()]
        second = next(i for i, t in enumerate(texts) if "second" in t)
        await row.nth(second).locator(".h-mark-from").click()
        assert await w.until("() => document.querySelectorAll('tr.h-marked').length === 1"), "from here"
        assert "second" in await row.first.text_content()
        # a "to" is the moment of the mark too (rounded up: the mark itself is in it)
        await row.first.locator(".h-mark-to").click()
        assert await w.until("() => document.querySelectorAll('tr.h-marked').length === 1")
        got = await page.evaluate("() => { const f = document.querySelector('[data-h-filters]').elements; return [f.from.value, f.to.value]; }")
        assert got[0] and got[1] and got[0] <= got[1], got
    finally:
        await w.app.state.history.close()


async def console_late_library(w):
    for m in ("board1", "board2"):
        st, got = await w.call("POST", "/api/console/library", {"level": "mapping", "mapping": m,
                                                               "kind": "command", "name": "cmd of " + m, "text": "x"})
        assert st == 201, got
    held, answered = asyncio.Event(), []

    async def late(req, path):
        st, body = await w.call("GET", path)
        await held.wait()
        answered.append(1)
        return st, body
    w.on("GET", r"/api/console/library\?mapping=board1", late)
    await console(w, "board1")
    await show_console(w, "board2")
    names = "() => [...document.querySelectorAll('.cmds-group[data-level=mapping] .cmd-item button:first-child')].map(b => b.textContent).join()"
    assert await w.until("() => document.querySelector('.cmds-group[data-level=mapping] .cmd-item')")
    async with w.page.expect_response(re.compile("library.mapping=board1")):
        held.set()
    await w.page.wait_for_timeout(300)
    assert answered and await w.page.evaluate(names) == "cmd of board2", await w.page.evaluate(names)


# ------------------------------------------------------------ bootenv.js
async def boot_pane(w):
    await console(w, bootloader=True)
    await w.page.wait_for_selector("#bootenv-pane .be-info p")
    return w.page.locator("#bootenv-pane .be-body")


def text_of(sel):
    return f"() => (document.querySelector('{sel}') || {{}}).textContent || ''"


async def boot_polls(w):
    page = w.page

    def view(state):
        return 200, {"id": "j1", "state": state, "progress": {"phase": "write"},
                     "result": {"detail": "all written"} if state == "done" else {}}
    one = sequence_of(view("running"), BAD, view("running"), view("done"))
    w.on("POST", r"/bootenv/pull$", fixed(202, {"job": "j1"}))
    w.on("GET", r"/api/bootenv/jobs/j1\?", one)
    body = await boot_pane(w)
    await page.click("#bootenv-pane button:has-text('Read from the board')")
    assert await w.until("() => /running.*writing.*trying again/.test(document.querySelector('.be-body').textContent)"), \
        await body.text_content()
    assert await w.until("() => /all written/.test(document.querySelector('.be-body').textContent)"), \
        f"{one.n} polls: {await body.text_content()}"
    # a job the server does not know (404): said, no more polls
    w.answers.clear()
    gone = sequence_of((404, {"detail": "No such job."}))
    w.on("POST", r"/bootenv/pull$", fixed(202, {"job": "j1"}))
    w.on("GET", r"/api/bootenv/jobs/j1\?", gone)
    await page.click("#bootenv-pane button:has-text('Read from the board')")
    assert await w.until("() => /No such job/.test(document.querySelector('.be-body').textContent)")
    # several boards
    w.answers.clear()

    def boards(state):
        return 200, {"id": "b1", "state": state, "jobs": [
            {"mapping_name": m, "state": state, "result": {}, "progress": {"phase": "write"}} for m in ("board1", "board2")]}
    many = sequence_of(boards("running"), BAD, boards("running"), boards("done"))
    w.on("GET", r"/bootenv/mappings$", fixed(200, {"mappings": [
        {"id": m, "name": m, "supported": True, "reason": "", "default": "lab2", "default_mode": "merge",
         "bootloader": {"type": "uboot"}} for m in ("board1", "board2")]}))
    w.on("POST", r"/bootenv/apply-bulk$", fixed(202, {"bulk": {"id": "b1"}}))
    w.on("GET", r"/bootenv/bulks/b1$", many)
    w.on("POST", r"/bootenv/bulks/b1/stop$", fixed(403, {"detail": "not your run"}))
    await page.click("#bootenv-pane button:has-text('Several boards')")
    await body.locator("button:has-text('Start')").click()
    await body.locator("button:has-text('Stop all')").click()
    assert await w.until("() => /not your run/.test(document.querySelector('.be-body').textContent)"), \
        "Stop all's refusal is not said"
    assert await w.until("() => document.querySelectorAll('.be-body table tr td:nth-child(2)').length === 2 && "
                         "[...document.querySelectorAll('.be-body table tr td:nth-child(2)')].every(t => t.textContent === 'done')"), \
        f"{many.n} polls: {await body.text_content()}"
    assert gone.n == 1, gone.n


async def boot_jobs_list(w):
    page = w.page
    now, polls, fail = [job()], [0], []

    async def jobs(req, path):
        polls[0] += 1
        return fail.pop() if fail else (200, {"jobs": now})
    w.on("GET", r"/bootenv/jobs\?mapping", jobs)
    w.on("POST", r"/bootenv/jobs/j1/stop$", fixed(404, {"detail": "No such job (finished)."}))
    body = await boot_pane(w)
    await page.click("[data-be-act=jobs]")
    stop = body.locator("td button:has-text('Stop')")
    await stop.focus()
    fail.append(BAD)
    now = [job(title="changed")]
    assert await w.until("() => /trying again/.test(document.querySelector('.be-body').textContent)"), "a failed poll is not said"
    assert await stop.count() == 1, "the list went with a failed poll"
    assert await w.until("() => /changed/.test(document.querySelector('.be-body').textContent)"), \
        f"no refresh after a failed poll ({polls[0]})"
    assert await page.evaluate("() => document.activeElement.textContent") == "Stop", "the focus is lost"
    # pressed across a change of the list
    box = await stop.bounding_box()
    await page.mouse.move(box["x"] + 9, box["y"] + 9)
    await page.mouse.down()
    now, n = [job(title="again")], polls[0]
    assert await w.wait(lambda: polls[0] > n)
    await page.wait_for_timeout(100)
    await page.mouse.up()
    assert await w.until("() => /No such job \\(finished\\)/.test(document.querySelector('.be-body').textContent)", ms=6000), \
        "Stop pressed across a refresh did nothing, or its refusal is not said"


async def boot_refusals(w):
    page = w.page
    body = await boot_pane(w)
    await page.click("#bootenv-pane button:has-text('Apply a profile')")
    go = body.locator("button:has-text('Start')")
    await go.wait_for()
    for _ in range(2):   # (refused, tried again as it is: one reason, not two)
        await go.click()
        assert await w.until("() => document.querySelectorAll('.be-body p.err').length === 1")
        assert await w.until("() => ![...document.querySelectorAll('.be-body button.primary')].pop().disabled", ms=4000), \
            "Start stays disabled after a refusal"
    # the job's Stop, the dirty mark
    w.on("POST", r"/bootenv/pull$", fixed(202, {"job": "j1"}))
    w.on("GET", r"/api/bootenv/jobs/j1\?", fixed(200, {"id": "j1", "state": "running", "progress": {}, "result": {}}))
    w.on("POST", r"/bootenv/jobs/j1/stop$", fixed(404, {"detail": "No such job (finished)."}))
    await page.click("#bootenv-pane button:has-text('Read from the board')")
    await body.locator("button:has-text('Stop')").click()
    assert await w.until("() => /No such job/.test(document.querySelector('.be-body').textContent)", ms=4000), \
        "a job's Stop: its refusal is not said"

    async def dirty(req, path):
        _st, d = await w.call("GET", path)
        return 200, {**d, "dirty": {"detail": "x"}}
    w.on("GET", r"/board1/bootenv/default$", dirty)
    w.on("DELETE", r"/bootenv/dirty$", fixed(409, {"detail": "a job runs"}))
    await boot_pane(w)
    await page.click("#bootenv-pane .be-info button")
    assert await w.until("() => /a job runs/.test(document.querySelector('.be-info').textContent)", ms=4000), \
        "the dirty mark's refusal is not said"
    # Settings: the power-on store's alarm, a profile's lines
    w.answers.clear()

    async def alarm(req, path):
        _st, d = await w.call("GET", path)
        return 200, {**d, "power_store_unreadable": "it can't be read"}
    w.on("GET", r"/bootenv/settings$", alarm)
    w.on("DELETE", r"/bootenv/power-on/unreadable$", fixed(409, {"detail": "fix its access first"}))
    await page.goto(BASE + "/settings#bootloader-profiles")
    await page.click("[data-be=settings] button.danger")
    assert await w.until("() => /fix its access first/.test(document.querySelector('[data-be=settings]').textContent)", ms=4000), \
        "the alarm's refusal is not said"
    await page.click("[data-be-new]")
    editor = page.locator("[data-be=editor]")
    await editor.locator("input").first.fill("typo")
    lines = "# printed\nipaddr=10.0.0.9\n\nbootdelay 5\nEnvironment size: 20/131068 bytes"
    await editor.locator("textarea").first.fill(lines)
    await editor.locator("button:has-text('Save')").click()
    assert await w.until("() => /bootdelay 5/.test(document.querySelector('[data-be=editor] p.err')?.textContent)", ms=5000), \
        await editor.locator("p").last.text_content()
    st, _d = await w.call("GET", "/api/bootenv/profiles/typo")
    assert st == 404, "a profile was saved without a line it was given"
    await editor.locator("textarea").first.fill(lines.replace("delay 5", "delay=5"))
    await editor.locator("button:has-text('Save')").click()
    assert await w.until("() => /Saved/.test(document.querySelector('[data-be=editor]').textContent)")
    _st, prof = await w.call("GET", "/api/bootenv/profiles/typo")
    assert prof["vars"] == {"ipaddr": "10.0.0.9", "bootdelay": "5"}, prof["vars"]
    assert "1 variable" in await page.text_content("[data-be=profiles]") and \
        "1 variables" not in await page.text_content("[data-be=profiles]")


async def boot_late_default(w):
    held, asked = asyncio.Event(), []

    async def late(req, path):
        asked.append(path)
        st, body = await w.call("GET", path)
        await held.wait()
        return st, body
    w.on("GET", r"/board1/bootenv/default$", late)
    await console(w, "board1", True)
    assert await w.wait(lambda: asked)
    await show_console(w, "board2", True)
    assert await w.until("() => /No default environment/.test((document.querySelector('.be-info') || {}).textContent)")
    async with w.page.expect_response(re.compile("board1/bootenv/default")):
        held.set()
    await w.page.wait_for_timeout(300)
    said = await w.page.text_content(".be-info")
    assert "No default environment" in said, f"board2's pane: {said}"


async def turkish_words(w):
    page = w.page
    w.on("GET", r"/api/console/jobs\?", fixed(200, {"jobs": [
        job("j1", "failed", result={"state": "failed", "reason": "failed"})]}))
    w.on("POST", r"/bootenv/pull$", fixed(202, {"job": "j9"}))
    w.on("GET", r"/api/bootenv/jobs/j9\?", fixed(200, {"id": "j9", "state": "interrupted", "progress": {},
                                                       "result": {"state": "interrupted", "reason": "interrupted"}}))
    await boot_pane(w)
    await page.wait_for_selector(".cmd-job")
    said = await page.text_content(".cmd-job .sub")
    assert said == "bir hata yüzünden bitti", said
    await page.locator("#bootenv-pane button.primary").first.click()
    await page.wait_for_selector("#bootenv-pane .be-result")
    assert "ser2netweb çalışırken durdu" in await page.text_content(".be-result") or \
        "interrupted" not in await page.text_content(".be-result"), await page.text_content(".be-result")
    await page.click("[data-cmd-new]")
    await page.locator("#cmds-pane select").nth(0).select_option("sequence")
    await page.locator("#cmds-pane fieldset").nth(1).locator("> button").click()
    kinds = await page.locator("#cmds-pane .cmds-row select").first.locator("option").all_text_contents()
    assert kinds == ["metin", "bir tam sayı", "IPv4", "MAC", "hex", "seçenek"], kinds
    await page.goto(BASE + "/settings#bootloader-profiles")
    await page.click("[data-be-new]")
    types = await page.locator("[data-be=editor] select option").all_text_contents()
    assert types == ["U-Boot", "özel"], types


# ------------------------------------------------------------ can-record.js
def frames_put(w, tid, n, ident, step_us=100):
    """n frames of `ident` into a timeline, as it keeps them (not through its pending ones,
    which belong to its own thread)."""
    from ser2netweb.can.frame import Frame
    from ser2netweb.can.timeline import Item
    line = w.app.state.can.records.job(tid)
    now = time.time_ns() - 2_000_000_000 - n * step_us * 1000
    with line._lock:
        for i in range(n):
            ts, line._seq = now + i * step_us * 1000, line._seq + 1
            frame = Frame(line._seq, ts, 0, ident, 0, 1, bytes([i % 256]), 0)
            line._final.append((line._seq, Item(ts, f"can:{BUS}", "frame", "rx", frame, b"", ""), False))
            line._bytes += line.ITEM_BYTES
    return line


async def can_timeline(w):
    page, ids = w.page, []
    for label in ("first", "second"):
        st, tl = await w.call("POST", "/api/can/timelines", {"label": label, "buses": [BUS], "mappings": []})
        assert st == 201, tl
        ids.append(tl["id"])
    a, b = ids
    frames_put(w, a, 500, 0x111)
    frames_put(w, b, 40, 0x222)
    by_id = """() => { const n = {}; document.querySelectorAll('[data-tl-rows] tr:not(.tl-lost)').forEach(r => {
        const k = r.lastChild.textContent.split(' ')[0]; n[k] = (n[k] || 0) + 1; }); return n; }"""
    hold = asyncio.Event()
    hold.set()
    asked, arriving = [], 0

    async def items(req, path):
        asked.append(path)
        if arriving and a in path:      # (a few new ones between two answers)
            frames_put(w, a, arriving, 0x333)
        st, body = await w.call("GET", path)
        if a in path:
            await hold.wait()
        return st, body
    w.on("GET", r"/timelines/[^/]+/items", items)
    await page.goto(BASE + "/can/timeline")
    await page.wait_for_selector(f"#tl-{a}-show")
    show = "id => document.querySelector(`#tl-${id}-show`).click()"
    await page.evaluate(show, a)
    assert await w.until("() => document.querySelectorAll('[data-tl-rows] tr').length >= 500"), "not shown"
    # Show on the second while a poll of the first is on its way
    hold.clear()
    n = len(asked)
    frames_put(w, a, 60, 0x111)
    assert await w.wait(lambda: any(a in p for p in asked[n:]))
    await page.evaluate(show, b)
    await page.wait_for_timeout(300)
    hold.set()
    assert await w.until("() => document.querySelectorAll('[data-tl-rows] tr').length >= 40"), await page.evaluate(by_id)
    await page.wait_for_timeout(1500)
    assert await page.evaluate(by_id) == {"222": 40}, await page.evaluate(by_id)
    # a timeline that keeps many items opens at its newest
    line = frames_put(w, a, 30000, 0x333)
    opened, arriving = line._seq, 3
    n = len(asked)
    await page.evaluate(show, a)
    assert await w.until("() => document.querySelectorAll('[data-tl-rows] tr').length === 2000"), await page.evaluate(by_id)
    seen = [int(re.search(r"after=(\d+)", p).group(1)) for p in asked[n:] if a in p]
    assert min(x for x in seen if x) >= opened - 2000, seen
    arriving = 0
    assert await w.wait(lambda: f"after={line._seq}&" in asked[-1]), (line._seq, asked[-1])   # (all fetched)
    assert await page.locator("[data-tl-rows] tr.tl-lost").count() == 0, "items left out while it was opened"
    assert await page.evaluate(by_id) == {"333": 2000}, await page.evaluate(by_id)
    # and stays there when more come than it fetches
    frames_put(w, a, 9000, 0x444)
    frames_put(w, a, 1, 0x555)
    assert await w.until("() => /^555/.test((document.querySelector('[data-tl-rows] tr:last-child td:last-child') || {}).textContent)"), \
        await page.evaluate(by_id)
    skipped = await page.locator("[data-tl-rows] tr.tl-lost").all_text_contents()
    assert len(skipped) == 1 and "8001 items not shown here" in skipped[0], skipped
    end = "() => { const s = document.querySelector('[data-tl-scroll]'); return s.scrollHeight - s.scrollTop - s.clientHeight < 5; }"
    assert await w.until(end, ms=3000), "the view left the newest items"
    for tid in ids:
        await w.call("POST", f"/api/can/timelines/{tid}/stop", {})


OBSERVE = """sel => { window.__put = 0; new MutationObserver(l => l.forEach(m => window.__put += m.addedNodes.length))
    .observe(document.querySelector(sel), {childList: true, subtree: true, characterData: true}); }"""


async def can_recording(w):
    page = w.page
    # nothing going on: the live regions are left alone
    for tab, sel, path in (("recording", "[data-rec-captures]", "/captures$"), ("replay", "[data-rp-list]", "/replays$"),
                           ("simulation", "[data-rb-state]", "/restbus$"), ("tools", "[data-jobs-list]", "/jobs$")):
        await page.goto(f"{BASE}/can/{BUS}?{tab}#{tab}")
        n = w.count("GET", path)
        assert await w.wait(lambda: w.count("GET", path) >= n + 2)
        assert await w.until("s => !/Loading/.test(document.querySelector(s).textContent)", sel)
        await page.evaluate(OBSERVE, sel)
        n = w.count("GET", path)
        assert await w.wait(lambda: w.count("GET", path) >= n + 3)
        assert await page.evaluate("() => window.__put") == 0, f"{tab}: put in anew at every poll"
    # a card, one failed poll
    st, cap = await w.call("POST", API + "/captures", {"label": "probe", "format": "candump", "pre_s": 0, "stop": None,
                                                      "start": {"kind": "frame", "can_id": "7AB"}, "post_s": None})
    assert st in (200, 201, 202), cap
    fail = []

    async def once(req, path):
        return fail.pop() if fail else None
    w.on("GET", API + r"/captures$", once)
    await page.goto(f"{BASE}/can/{BUS}?c#recording")
    await page.wait_for_selector("[data-rec-captures] [data-card]")
    fail.append(BAD)
    assert await w.until("() => document.querySelector('[data-rec-captures] .banner.error')"), "a failed poll is not said"
    assert await w.until("() => document.querySelector('[data-rec-captures] [data-card]') && "
                         "!document.querySelector('[data-rec-captures] .banner.error')", ms=5000), "its banner stays"
    # a recording being replayed since the list was drawn: why it is not deleted
    for i in range(3):
        await w.call("POST", API + "/send", {"id": "124", "data": f"0{i}"})
    st, rec = await w.call("POST", API + "/recordings", {"format": "candump", "label": "one"})
    name = rec["result"]["files"][0]
    _st, frozen = await w.call("GET", API + "/recordings")
    frozen["formats"]["blf"] = False
    w.on("GET", API + r"/recordings$", fixed(200, frozen))
    await page.goto(f"{BASE}/can/{BUS}?d#recording")
    delete = page.locator("tr:has-text('-one-') button.danger")
    await delete.wait_for()
    st, rp = await w.call("POST", API + "/replays", {"file": name, "loops": 0, "gap_ms": 20})
    assert st in (200, 201, 202), rp
    await delete.click()
    assert await w.until("() => /being replayed/.test((document.querySelector('#ui-alert') || {}).textContent)", ms=5000), \
        await page.text_content("#ui-alert")
    # python-can is missing: said on the format, once
    said = await page.locator("#panel-recording [data-rec-format] option[value=blf]").first.text_content()
    assert said == "Vector BLF (.blf) (needs python-can)", said
    # the endless replay
    await page.goto(f"{BASE}/can/{BUS}?e#replay")
    assert await w.until("() => /[0-9] frames sent/.test((document.querySelector('[data-rp-list] li') || {}).textContent)")
    said = await page.text_content("[data-rp-list] li")
    assert re.fullmatch(r"\d+ frames? sent \(loop \d+\), at [\d.]+ s; 3 frames and 0\.060 s per loop\.", said), said
    await w.call("POST", f"{API}/replays/{rp['id']}/stop", {})


# ------------------------------------------------------------ can.js, can-tools.js
async def can_identifiers(w):
    n = [0]

    async def ids(req, path):
        n[0] += 1
        return 200, {"ids": [{"id": f"{0x100 + i:X}", "can_id": 0x100 + i, "count": n[0], "tx": 0, "len": 8,
                              "data": f"{(n[0] + i) % 256:02x}" * 4 + "00" * 4, "fd": False, "brs": False, "rtr": False,
                              "last_ts": "1", "age_ms": 5, "period_min_ms": 9, "period_avg_ms": 10,
                              "period_max_ms": 11, "steady_s": 20, "timeout": False} for i in range(40)]}
    w.on("GET", API + r"/ids$", ids)
    await w.page.goto(f"{BASE}/can/{BUS}#ids")
    assert await w.until("() => document.querySelectorAll('[data-ids-body] .byte.chg').length >= 160")
    cdp = await w.ctx.new_cdp_session(w.page)
    await cdp.send("Performance.enable")

    async def layouts():
        return {m["name"]: m["value"] for m in (await cdp.send("Performance.getMetrics"))["metrics"]}["LayoutCount"]
    a, k = await layouts(), n[0]
    assert await w.wait(lambda: n[0] >= k + 3)
    per = (await layouts() - a) / (n[0] - k)
    assert per < 40, f"{per:.0f} layouts per refresh for 160 changed bytes"


async def can_tools(w):
    page = w.page
    posts, puts, k = [], [], [0]

    async def start(req, path):
        posts.append(json.loads(req.post_data)["params"])
        return 409, {"detail": "(test)"}

    async def put(req, path):
        puts.append(json.loads(req.post_data))
        return 409, {"detail": "(test)"}

    async def jobs(req, path):
        k[0] += 1
        return 200, {"id": BUS, "kinds": [], "jobs": [
            {"id": f"t{k[0]}", "kind": "canfdtest", "state": "done", "user": "admin", "started": 1.0, "elapsed_s": 1,
             "summary": "", "params": {}, "progress": {}, "verdict": "fail",
             "result": {"problems": {"items": [{"n": i, "kind": "lost", "expected": "%016x" % i, "got": "", "at_ms": i}
                                              for i in range(200)]}}}]}
    w.on("POST", API + r"/jobs$", start)
    w.on("PUT", API + r"/settings$", put)
    w.on("GET", API + r"/jobs$", jobs)
    await page.goto(f"{BASE}/can/{BUS}#tools")
    await page.wait_for_selector("[data-jobs-list] [data-job]")
    # whole numbers as the browser reads them
    await page.fill("#tp-canfdtest-count", "1e5")
    await page.click("#tool-canfdtest-start")
    assert await w.wait(lambda: posts) and posts[0]["count"] == 100000, posts
    await page.click("#tab-settings")
    pick = page.locator("#can-settings [data-s=bitrate]")
    await pick.select_option("custom")
    await page.locator(f"#can-settings [name='{await pick.get_attribute('data-custom')}']").fill("2.5e5")
    await page.click("#can-settings button[type=submit]")
    assert await w.wait(lambda: puts) and puts[0]["bitrate"] == 250000, puts
    # the cards of jobs that are gone
    await page.click("#tab-tools")
    cdp = await w.ctx.new_cdp_session(page)

    async def nodes():
        await cdp.send("HeapProfiler.collectGarbage")
        await cdp.send("HeapProfiler.collectGarbage")
        return (await cdp.send("Memory.getDOMCounters"))["nodes"]
    before, k0 = await nodes(), k[0]
    while k[0] < k0 + 15:
        await page.evaluate("() => document.dispatchEvent(new CustomEvent('can:tab', {detail: 'tools'}))")
        await page.wait_for_timeout(50)
    after = await nodes()
    assert after - before < 5000, f"{k[0] - k0} jobs later: DOM nodes {before} -> {after}"


async def can_fd_switched(w):
    page = w.page
    await page.goto(f"{BASE}/can/{BUS}#transmit")
    shown = "() => [...document.querySelectorAll('[data-fd-only]')].map(l => !l.hidden)"
    assert await page.evaluate(shown) == [False] * 4, await page.evaluate(shown)
    await page.click("#tab-settings")
    await page.locator("#can-settings select[name=fd]").select_option("true")
    await page.click("#can-settings button[type=submit]")
    assert await w.until("() => /Applied/.test(document.querySelector('[data-settings-result]').textContent)")
    await page.click("#tab-transmit")
    assert await w.until("() => [...document.querySelectorAll('[data-fd-only]')].every(l => !l.hidden)", ms=6000), \
        "Transmit offers no CAN FD"
    await page.fill("#send-id", "123")
    await page.fill("#send-data", "00112233445566778899AABB")
    await page.check("#send-fd")
    assert await page.text_content("[data-send-check]") == "12 bytes", await page.text_content("[data-send-check]")
    # switched back by somebody else
    st, got = await w.call("PUT", API + "/settings", {"fd": False})
    assert st == 200, got
    assert await w.until("() => [...document.querySelectorAll('[data-fd-only]')].every(l => l.hidden)", ms=6000), \
        "a change made elsewhere is not taken over"


# ------------------------------------------------------------ can-signals.js
async def can_signals(w):
    page = w.page
    for b in (BUS, LATE):
        st, got = await w.call("PUT", f"/api/can/buses/{b}/databases/x.dbc?attach=1", raw=DBC.encode())
        assert st in (200, 201), got
    await page.goto(f"{BASE}/can/{BUS}#signals")
    assert await w.until("() => document.querySelectorAll('[data-sig-send-msg] option').length === 3")
    pick = page.locator("[data-sig-send-msg]")

    async def send():
        n = await page.locator("[data-sig-send-results] li").count()
        await page.click("#sig-send-go")
        assert await w.until("n => document.querySelectorAll('[data-sig-send-results] li').length > n", n, 5000), \
            await page.evaluate("() => [...document.querySelectorAll('[data-sig]')].map(i => i.dataset.sig + ': ' + i.validationMessage)")
        said = await page.locator("[data-sig-send-results] li").first.text_content()
        got = re.search(r"→ \w+#(\w+) — (\w+)", said)
        assert got and got.group(2) == "sent", said
        return got.group(1)
    # two raw values with one name; a signal whose every value has a name is a plain choice
    await pick.select_option("Shift")
    await page.locator("[data-sig=Lever]").select_option(label="reserved (14)")
    assert (data := await send()) == "0E00", data
    await page.locator("[data-sig=Lever]").select_option(label="SNA (15)")
    assert (data := await send()) == "0F00", data
    assert await page.locator("[data-sig=Lamp] option").all_text_contents() == ["Off (0)", "On (1)"]
    # numbers with a few names: what is shown is what is sent; a number can be given
    await pick.select_option("Motor")
    temp, rpm = page.locator("[data-sig-number=Temp]"), page.locator("[data-sig-number=Rpm]")
    assert [await rpm.input_value(), await temp.input_value()] == ["0", "25"]
    assert await page.locator("[data-sig=Temp]").evaluate("e => e.options[e.selectedIndex].textContent") == "a number"
    assert (data := await send())[4:6] == "41", data
    await rpm.fill("3000")
    assert (data := await send())[:4] == "E02E", data
    await page.locator("[data-sig=Rpm]").select_option(label="SNA (65535)")
    assert not await rpm.is_visible() and (data := await send())[:4] == "FFFF", data
    # an untouched start value outside the range
    await pick.select_option("Sna")
    await page.fill("[data-sig=Speed]", "1500")
    assert (data := await send()) == "FFDC0500", data
    # two raw values with one name above the maximum (0.4 * 254 and 0.4 * 255, of 0..100)
    for raw in (254, 255):
        await page.locator("[data-sig=Torque]").select_option(label=f"SNA ({raw})")
        assert (data := await send()) == f"{raw:X}DC0500", data
    await page.locator("[data-sig=Torque]").select_option(label="a number")
    await page.fill("[data-sig-number=Torque]", "101")
    n = w.count("POST", "/signals/send")
    await page.click("#sig-send-go")
    await page.wait_for_timeout(300)
    assert w.count("POST", "/signals/send") == n, "an edited value outside the range was sent"
    # a whole number in full
    await w.call("POST", f"/api/can/buses/{OTHER}/send", {"id": "301", "data": "0000410087D61200"})
    row = "[...document.querySelectorAll('[data-sig-body] tr')].find(r => /Km/.test(r.textContent))"
    assert await w.until(f"() => {{ const r = {row}; return r && /^1234567 km/.test(r.children[2].textContent); }}"), \
        await page.text_content("[data-sig-body]")
    # the simulation's field: emptied, then a value refused
    st, got = await w.call("POST", API + "/restbus/start", {"nodes": ["ECU"]})
    assert st == 200, got
    await page.click("#tab-simulation")
    field = page.locator(".rb-msg:has-text('Motor') label:has-text('Temp') input")
    is_value = "v => { const l = [...document.querySelectorAll('.rb-msg label')].find(x => /Temp/.test(x.textContent)); return l && l.querySelector('input').value === v; }"
    assert await w.until(is_value, "25")
    n = w.count("PUT", "/restbus/values")
    await field.fill("")
    await field.press("Tab")
    assert await w.until(is_value, "25", 4000), await field.input_value()
    assert w.count("PUT", "/restbus/values") == n, "an emptied field was sent"
    await field.fill("999")
    await field.press("Tab")
    assert await w.until(is_value, "25", 6000), f"after a refusal the field says {await field.input_value()}"
    await w.call("POST", API + "/restbus/stop", {})
    # a bus started while its page is open
    await page.goto(f"{BASE}/can/{LATE}#signals")
    assert await w.until("() => /not running/.test(document.querySelector('[data-sig-body]').textContent)")
    st, got = await w.call("POST", f"/api/can/buses/{LATE}/start", {})
    assert st == 200, got
    assert await w.until("() => document.querySelectorAll('[data-sig-send-msg] option').length === 3", ms=8000), \
        await page.text_content("[data-sig-send-msg]")


PAGES_DBC = '''VERSION ""

BU_: ECU

BO_ 770 Diag: 2 ECU
 SG_ Page M : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ Volt m0 : 8|8@1+ (1,0) [0|255] "V" Vector__XXX
 SG_ Curr m1 : 8|8@1+ (1,0) [0|255] "A" Vector__XXX
 SG_ TooFar : 12|8@1+ (1,0) [0|255] "" Vector__XXX
'''


async def can_multiplexed(w):
    page = w.page
    await page.goto(f"{BASE}/can/{BUS}#signals")
    await page.set_input_files("[data-tab-panel=signals] input[type=file]", {
        "name": "pages.dbc", "mimeType": "text/plain", "buffer": PAGES_DBC.encode()})
    await page.click("[data-tab-panel=signals] form:has(input[type=file]) button[type=submit]")
    # what the reader left out: in the banner, and kept in the table
    assert await w.until("() => /TooFar/.test((document.querySelector('.banner.ok') || {}).textContent || '')"), \
        await page.text_content("[data-tab-panel=signals]")
    assert await w.until("() => [...document.querySelectorAll('td details li')].some(x => /TooFar/.test(x.textContent))")
    assert await w.until("() => document.querySelectorAll('[data-sig=Curr]').length === 1")
    assert await page.locator(".sig-field:has([data-sig=Curr])").text_content() == "Curr (A)0 … 255only with Page = 1"
    # a signal of another page: the one edited last goes out, on its page
    for name, value, want in (("Volt", "9", "0009"), ("Curr", "7", "0107")):
        await page.fill(f"[data-sig={name}]", value)
        n = await page.locator("[data-sig-send-results] li").count()
        await page.click("#sig-send-go")
        assert await w.until("n => document.querySelectorAll('[data-sig-send-results] li').length > n", n, 5000)
        said = await page.locator("[data-sig-send-results] li").first.text_content()
        assert f"#{want} — sent" in said, said
    # Stop asks with the clients of now, not of the page's load
    asked = []
    page.on("dialog", lambda dialog: asked.append(dialog.message))   # (_app_page answers it)
    await page.evaluate("() => document.querySelector('#can-header [data-clients-now]').setAttribute('data-clients-now', '3')")
    await page.click("#bus-stop")
    assert asked and "3 clients are disconnected" in asked[0], asked


# ------------------------------------------------------------ can-trace.js
FEED = """() => { let seq = 0, ts = 1766600000000;
  window.__event = (d) => { const b = new TextEncoder().encode(JSON.stringify(d)), m = new Uint8Array(b.length + 1);
    m[0] = 2; m.set(b, 1); window.__ws.onmessage({data: m.buffer}); };
  window.__feed = (n, ids) => { while (n > 0) { const c = Math.min(500, n), buf = new ArrayBuffer(3 + c * 42), dv = new DataView(buf);
      dv.setUint8(0, 1); dv.setUint16(1, c, true);
      for (let i = 0, p = 3; i < c; i++, p += 42) { seq++; ts += 0.25;
        dv.setBigUint64(p, BigInt(seq), true); dv.setBigUint64(p + 8, BigInt(Math.round(ts * 1000)) * 1000n, true);
        dv.setUint32(p + 24, ids ? (0x80000000 + seq) >>> 0 : 0x100 + seq % 100, true); dv.setUint8(p + 29, 8); }
      window.__ws.onmessage({data: buf}); n -= c; } };
  window.__event({event: 'hello', session: 5, bus: {since: 1, ring: {last_seq: 0}}}); }"""


async def can_trace(w):
    page = w.page
    await page.goto(f"{BASE}/can/{BUS}")
    assert await w.until("() => window.__ws && window.__ws.onmessage")
    await page.evaluate(FEED)
    await page.evaluate("() => window.__feed(1, true)")
    assert await w.until("() => /^1 frame kept · 1 shown/.test(document.querySelector('[data-trace-count]').textContent)", ms=4000), \
        await page.text_content("[data-trace-count]")
    kept = "document.querySelector('[data-can-page]')._trace.kept()"
    s = "document.querySelector('[data-trace-scroll]')"
    for top in (0, 200000):   # (the list at its very top, and in its middle)
        await page.click("[data-trace-clear]")
        await page.evaluate("() => window.__feed(21000)")
        assert await w.until(f"() => {s}.scrollTop > 300000")
        await page.evaluate(f"t => {{ {s}.scrollTop = t; }}", top)
        await page.wait_for_timeout(200)
        await page.evaluate("() => window.__feed(2500)")
        assert await w.until(f"() => {kept} === 20000"), await page.evaluate(f"() => {kept}")
        await page.wait_for_timeout(200)
        await page.evaluate(f"() => {{ {s}.scrollTop = {s}.scrollHeight; }}")
        await page.wait_for_timeout(200)
        for _ in range(3):
            await page.evaluate("() => window.__feed(100)")
            await page.wait_for_timeout(150)
        left = f"{s}.scrollHeight - {s}.scrollTop - {s}.clientHeight"
        assert await w.until(f"() => {left} < 25", ms=3000), f"from {top}: {await page.evaluate(f'() => {left}')} px above the end"
    # ever new identifiers
    await page.click("[data-trace-clear]")
    cdp = await w.ctx.new_cdp_session(page)

    async def heap():
        await cdp.send("HeapProfiler.collectGarbage")
        await cdp.send("HeapProfiler.collectGarbage")
        return (await cdp.send("Runtime.getHeapUsage"))["usedSize"] / 1e6
    before = await heap()
    for _ in range(15):
        await page.evaluate("() => window.__feed(20000, true)")
        await page.wait_for_timeout(130)
    after = await heap()
    assert after - before < 12, f"300000 identifiers: heap {before:.0f} -> {after:.0f} MB"


async def assistant_token_rights(w):
    page = w.page
    await page.goto(BASE + "/settings/assistant-tokens/new")

    async def radio(right, value):
        return await page.evaluate(
            """([r, v]) => { const i = document.querySelector(`input[name=right_${r}][value=${v}]`);
            return [i.checked, i.disabled]; }""", [right, value])
    assert await radio("read", "free") == [True, False]
    await page.check("input[name=right_read][value=no]")
    assert await radio("read", "no") == [True, False]      # (nothing else is chosen: it may)
    await page.check("input[name=right_send][value=ask]")
    assert await radio("read", "free") == [True, False] and await radio("read", "no") == [False, True]
    await page.check("input[name=right_send][value=no]")
    assert await radio("read", "no") == [False, False]
    for preset in await page.query_selector_all("[data-preset]"):
        await preset.click()
        assert (await radio("read", "free"))[0]


CHECKS = [
    (assistant_token_rights, BOARDS, {}),
    (console_editor, BOARDS, {}), (console_bulk, BOARDS, {}), (console_jobs, BOARDS, {}),
    (console_replay, BOARDS, {}), (console_lines, BOARDS, {}),
    (history_marks, BOARDS, {}),
    (console_late_library, BOARDS, {}), (boot_polls, BOARDS, {}), (boot_jobs_list, BOARDS, {}),
    (boot_refusals, BOARDS, {}), (boot_late_default, BOARDS, {}), (turkish_words, BOARDS, {"lang": "tr"}),
    (can_timeline, buses("uis1"), {"can": True}), (can_recording, buses("uis2"), {"can": True}),
    (can_identifiers, buses("uis3"), {"can": True}), (can_tools, buses("uis4"), {"can": True}),
    (can_fd_switched, buses("uis5"), {"can": True}), (can_signals, buses("uis6"), {"can": True}),
    (can_trace, buses("uis7"), {"can": True}), (can_multiplexed, buses("uis8"), {"can": True}),
]


async def checks(what: list, only: str) -> list[str]:
    from playwright.async_api import async_playwright
    bad = []
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except Exception as e:   # (its browser was not downloaded)
            return [f"SKIP Playwright's Chromium is not available ({type(e).__name__})"]
        for check, config, how in what:
            if only not in check.__name__:
                continue
            t0, name = time.monotonic(), check.__name__
            try:
                async with app_page(browser, json.loads(json.dumps(config)), **how) as w:
                    await check(w)
                    assert not w.errors, w.errors
                said = "OK"
            except Exception as e:
                said = f"{type(e).__name__}: {e}"
                line = next((f.tb_lineno for f in _frames(e) if f.tb_frame.f_code.co_name == name), 0)
                bad.append(f"{name} (line {line}): {said[:600]}")
            print(f"{name}: {said[:300]} ({time.monotonic() - t0:.0f} s)", flush=True)
        await browser.close()
    return bad


def _frames(e):
    tb = e.__traceback__
    while tb is not None:
        yield tb
        tb = tb.tb_next


def run_checks(what: list, about: str) -> None:
    """`what`: (check, its page's configuration, app_page's other arguments)."""
    try:
        import playwright.async_api  # noqa: F401
        bad = asyncio.run(checks(what, sys.argv[1] if len(sys.argv) > 1 else ""))
    except ImportError:
        bad = ["SKIP Playwright is not installed"]
    if bad and bad[0].startswith("SKIP"):
        assert not REQUIRED, f"SER2NETWEB_UI_TESTS=1 but {bad[0][5:]}"
        print(f"SKIP browser scripts test: {bad[0][5:]} "
              "(pip install playwright && python -m playwright install chromium)")
        return
    assert not bad, "UI scripts:\n  " + "\n  ".join(bad)
    print(f"\nPASS: UI scripts ({about})")


if __name__ == "__main__":
    run_checks(CHECKS, "the console's commands, the bootloader pages, a CAN bus's page")
