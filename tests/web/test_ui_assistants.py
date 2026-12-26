"""The Assistants page and what the other pages show of assistants, in a real browser (tests/
_app_page.py: the app answers in this process; skips without Playwright, as test_ui_scripts):

  * two clicks on "Allow once" (60 to 450 ms apart) answer one request: its card stays where it
    was with "Allowed by you", the next one's buttons don't come under the pointer;
  * a request can't be answered until it has stood in its place, unmoved, for a second: with the
    mouse, Enter or Space; one pressed too early says why; also after another one above it went,
    after the page scrolled by itself because it got shorter, and after its own question changed;
    a click on something else is never taken;
  * while an answer is on its way none of the three buttons sends another; an answer that failed
    can be given again;
  * the keyboard focus goes to what became of the request; an answer that comes too late says who
    was first, with Take over beside it, which can't be clicked by mistake either;
  * an answered card is as high as it was at every width, whatever it says; Take over goes once
    it was used; after a no, "Ask again now" is there;
  * a refresh keeps how far a long text was scrolled, and the focus;
  * nothing on the other pages moves when a request comes: the count has its place in the bar;
  * the link and the console's bar come without a reload once there is an assistant token.

Run: python3 tests/web/test_ui_assistants.py [part of a check's name]
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root and lib/ on sys.path)
from tests._app_page import BASE, Page
from tests.web.test_assistants import ASK, FREE, A, C, config, token
from tests.web.test_ui_scripts import run_checks

from ser2netweb import desk as D

CONFIG = {k: v for k, v in config([token(1, "free", FREE), token(2, "ask", ASK)]).items()
          if k not in ("users", "api_tokens")}
# the clock the page's script measures the second with, stopped while a check looks (Desk.stop)
CLOCK = """{ const real = performance.now.bind(performance); window.testStopped = null;
  performance.now = () => window.testStopped === null ? real() : window.testStopped; }"""
OVER = """([x, y]) => { const e = document.elementFromPoint(x, y), b = e && e.closest('button');
  return b ? b.id : ''; }"""


class Desk:
    """The page's desk, as an assistant and another person use it."""

    def __init__(self, w: Page) -> None:
        self.w, self.page, self.desk = w, w.page, w.app.state.desk
        self.tasks: list[asyncio.Task] = []

    async def ask(self, data: bytes, what: str = "", line: str = A, right: str = "send", **more):
        """(the request, the call that waits for it: its result or the refusal's code)"""
        token = next(t for t in self.w.app.state.config.assistant_tokens if t.name == "ask")
        had = {a.id for a in self.desk.waiting()}

        async def go() -> str:
            try:
                await self.desk.permit(token, line, D.Action(
                    right, what or f"send {len(data)} bytes", data, **more), wait_s=50)
                return "ok"
            except D.Refused as e:
                return e.code
        call = asyncio.ensure_future(go())
        self.tasks.append(call)
        await asyncio.sleep(0.01)
        return next(a for a in self.desk.waiting() if a.id not in had), call

    def fresh(self) -> None:
        for t in self.tasks:
            t.cancel()
        self.tasks.clear()
        for line in list(self.desk._lines):
            self.desk._end_line(line, "test", "test")
        self.desk._acted.clear()
        self.desk._noes.clear()
        self.desk._over.clear()

    async def stop(self) -> None:
        """No time passes for the page's script until go()."""
        await self.page.evaluate("() => { window.testStopped = performance.now(); }")

    async def later(self, ms: int) -> None:
        """`ms` later on the stopped clock; the script has looked again."""
        await self.page.evaluate("ms => { window.testStopped += ms; }", ms)
        await self.page.wait_for_timeout(700)

    async def go(self) -> None:
        await self.page.evaluate("() => { window.testStopped = null; }")

    async def open(self, *asks) -> None:
        await self.page.add_init_script(CLOCK)
        await self.page.goto(BASE + "/assistants")
        for a in asks:
            await self.page.wait_for_selector(f"#ask-{a.id}")

    async def at(self, selector: str) -> tuple[float, float]:
        """The middle of an element in the window (scrolled to first)."""
        await self.page.locator(selector).scroll_into_view_if_needed()
        box = await self.page.locator(selector).bounding_box()
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    async def ready(self, ask, answer: str = "once") -> None:
        assert await self.w.until(
            "id => { const b = document.getElementById(id); return b && "
            "b.getAttribute('aria-disabled') === 'false'; }", f"ask-{ask.id}-{answer}", 5000)

    async def text(self, selector: str) -> str:
        return (await self.page.inner_text(selector)).strip()


async def two_clicks(w: Page) -> None:
    lab = Desk(w)
    for gap in (60, 120, 200, 300, 450):
        lab.fresh()
        one, first = await lab.ask(b"version\r")
        two, second = await lab.ask(b"reboot\r\n")
        await lab.open(one, two)
        await lab.ready(one)
        x, y = await lab.at(f"#ask-{one.id}-once")
        below = await lab.at(f"#ask-{two.id}-once")
        x, y = await lab.at(f"#ask-{one.id}-once")
        await w.page.mouse.click(x, y)
        await w.page.wait_for_timeout(gap)
        await w.page.mouse.click(x, y)
        assert await w.until("id => document.getElementById(id)", f"ask-{one.id}-said", 5000)
        assert await first == "ok" and not second.done(), (gap, second)
        assert (await lab.text(f"#ask-{one.id}-said")).startswith("Allowed by you at"), gap
        for _ in range(3):   # (and later clicks there, while its card stands)
            assert await w.page.evaluate(OVER, [x, y]) != f"ask-{two.id}-once"
            await w.page.mouse.click(x, y)
        await asyncio.sleep(0.2)
        assert not second.done() and two.state == D.WAITING, gap
        now = await lab.at(f"#ask-{two.id}-once")
        assert max(abs(a - b) for a, b in zip(now, below)) <= 1, ("it moved", below, now)
        assert not await lab.text("#ui-alert"), await lab.text("#ui-alert")
    lab.fresh()


async def stands_a_second(w: Page) -> None:
    lab, page = Desk(w), w.page
    state = ("id => ['once', '15min', 'no'].map(x => document.getElementById(`ask-${id}-${x}`)"
             ".getAttribute('aria-disabled'))")
    # one that has just come: every button waits, and none of them answers
    await lab.open()
    await page.wait_for_selector("#ai-last-title")
    await lab.stop()
    one, first = await lab.ask(b"version\r", also=("control",))
    await page.wait_for_selector(f"#ask-{one.id}-once")
    assert await page.evaluate(state, one.id) == ["true"] * 3
    await page.mouse.click(*await lab.at(f"#ask-{one.id}-once"))
    await page.focus(f"#ask-{one.id}-15min")
    await page.keyboard.press("Enter")
    await page.keyboard.press("Space")
    assert "stood still for a second" in await lab.text("#ui-status")
    assert await page.locator("#ui-status .notice").count() == 1, "said once"
    await asyncio.sleep(0.1)
    assert one.state == D.WAITING and w.count("POST", "/approvals/") == 0
    await lab.later(900)
    assert await page.evaluate(state, one.id) == ["true"] * 3, "0.9 s are no second"
    await lab.later(110)
    assert await page.evaluate(state, one.id) == ["false"] * 3, "a second is"
    assert await page.evaluate("() => document.activeElement.id") == f"ask-{one.id}-15min"
    # a new one is below, and changes nothing about the first
    two, second = await lab.ask(b"reboot\r\n", also=("control",))
    await page.wait_for_selector(f"#ask-{two.id}-once")
    assert await page.evaluate(state, one.id) == ["false"] * 3, "it stands as it did"
    assert await page.evaluate(state, two.id) == ["true"] * 3
    ids = await page.evaluate("() => [...document.querySelectorAll('.ai-request')].map(e => e.id)")
    assert ids == [f"ask-{one.id}", f"ask-{two.id}"], ids
    # somebody else answers the first and its card goes: the second comes under the pointer
    await lab.go()
    await lab.ready(two)
    await lab.stop()
    x, y = await lab.at(f"#ask-{one.id}-once")
    await page.mouse.move(x, y)
    lab.desk.answer(one.id, "once", "somebody")
    await first
    lab.desk._over[one.id].shown = 0.0
    assert await w.until("id => !document.getElementById(id)", f"ask-{one.id}", 5000)
    assert await page.evaluate(OVER, [x, y]) == f"ask-{two.id}-once", "it is there now"
    assert await page.evaluate(state, two.id) == ["true"] * 3
    await page.mouse.click(x, y)
    await asyncio.sleep(0.1)
    assert two.state == D.WAITING, "a click meant for the first one"
    await lab.go()
    await lab.ready(two)
    await lab.stop()
    # its question changes (and nothing about its place): it has to be read again
    at = await lab.at(f"#ask-{two.id}-once")
    two.right = "control"
    await page.evaluate("() => htmx.trigger(document.body, 'refreshAssistants')")
    assert await w.until("([id, t]) => document.getElementById(id).textContent.includes(t)",
                         [f"ask-{two.id}-h", "control lines"], 5000)
    assert await page.evaluate(state, two.id) == ["true"] * 3
    assert await lab.at(f"#ask-{two.id}-once") == at
    await lab.go()
    await lab.ready(two)
    await page.keyboard.press("Shift+Tab")
    await page.focus(f"#ask-{two.id}-no")
    await page.keyboard.press("Space")
    assert await second == "denied"
    lab.fresh()


async def page_gets_shorter(w: Page) -> None:
    """The page is scrolled to its end, and gets shorter there: everything moves in the window."""
    lab, page = Desk(w), w.page
    await page.set_viewport_size({"width": 1300, "height": 850})
    one, first = await lab.ask(b"version\r")
    for i in range(40):
        lab.desk._note("free", "assistant-token:free", C, f"send {i}", "done")
    await lab.open(one)
    await lab.ready(one)
    await page.evaluate("() => window.scrollTo(0, 220)")
    before = await page.evaluate("() => window.scrollY")
    x, y = await lab.at(f"#ask-{one.id}-once")
    assert await page.evaluate("() => window.scrollY") == before > 100
    lab.desk.activity.clear()
    await lab.stop()
    await page.evaluate("() => htmx.trigger(document.body, 'refreshAssistants')")
    assert await w.until("y => window.scrollY < y", before, 5000), "it still fills the window"
    assert await page.evaluate(f"() => document.getElementById('ask-{one.id}-once')"
                               ".getAttribute('aria-disabled')") == "true"
    await page.mouse.click(*await lab.at(f"#ask-{one.id}-once"))
    await asyncio.sleep(0.1)
    assert one.state == D.WAITING and not first.done()
    lab.fresh()


async def one_answer_at_a_time(w: Page) -> None:
    lab, page = Desk(w), w.page
    one, first = await lab.ask(b"version\r")
    go, fail = asyncio.Event(), [True]

    async def slow(_req, _path):
        await go.wait()
        return (500, "no") if fail[0] else None
    w.on("POST", "/approvals/", slow)
    await lab.open(one)
    await lab.ready(one)
    await page.click(f"#ask-{one.id}-once")
    off = "() => [...document.querySelectorAll('.ai-answers button')].map(b => b.disabled)"
    assert await page.evaluate(off) == [True] * 3
    for answer in ("no", "15min", "once"):
        await page.mouse.click(*await lab.at(f"#ask-{one.id}-{answer}"))
    # (also when the panel is drawn anew meanwhile)
    lab.desk._note("free", "assistant-token:free", C, "send 1 CAN frame", "done")
    await page.evaluate("() => htmx.trigger(document.body, 'refreshAssistants')")
    assert await w.until("() => document.getElementById('assistants').textContent"
                         ".includes('send 1 CAN frame')", None, 5000)
    await page.mouse.click(*await lab.at(f"#ask-{one.id}-no"))
    assert w.count("POST", "/approvals/") == 1
    # it fails: it can be given again
    go.set()
    await w.until("() => document.getElementById('ui-alert').textContent.trim()", None, 5000)
    assert one.state == D.WAITING
    await lab.ready(one)
    fail[0] = False
    await page.click(f"#ask-{one.id}-once")
    assert await first == "ok" and w.count("POST", "/approvals/") == 2
    w.answers.clear()
    lab.fresh()


async def what_became_of_it(w: Page) -> None:
    lab, page = Desk(w), w.page
    one, first = await lab.ask(b"version\r")
    two, second = await lab.ask(b"reboot\r\n")
    await lab.open(one, two)
    await lab.ready(one)
    await page.focus(f"#ask-{one.id}-once")
    await page.keyboard.press("Enter")
    assert await w.until("id => document.activeElement && document.activeElement.id === id",
                         f"ask-{one.id}-said", 5000), "the focus is on what became of it"
    await page.keyboard.press("Enter")
    assert await first == "ok" and two.state == D.WAITING
    # its card goes after a moment: then the focus is on the heading, not at the page's top
    lab.desk._over[one.id].shown = 0.0
    assert await w.until("id => !document.getElementById(id)", f"ask-{one.id}", 5000)
    assert await w.until("() => document.activeElement.matches('[data-focus-back]')", None, 3000)
    # one that somebody else answers while the focus is on its button
    three, third = await lab.ask(b"reset\r")
    await page.wait_for_selector(f"#ask-{three.id}-no")
    await page.focus(f"#ask-{three.id}-no")
    lab.desk.answer(three.id, "once", "somebody")
    assert await third == "ok"
    assert await w.until("id => document.activeElement && document.activeElement.id === id",
                         f"ask-{three.id}-said", 5000)
    # somebody else is first: a late no says so, and the line can be taken over there
    await lab.ready(two, "no")
    x, y = await lab.at(f"#ask-{two.id}-no")

    async def held(_req, _path):   # (the page doesn't know yet)
        return 204, ""
    w.on("GET", "/api/assistants/panel", held)
    lab.desk.answer(two.id, "once", "somebody")
    assert await second == "ok"
    await page.mouse.click(x, y)
    assert await w.until("() => document.getElementById('ui-alert').textContent.trim()", None, 5000)
    said = await lab.text("#ui-alert")
    assert "Allowed by somebody at" in said and "It went out." in said, said
    await lab.stop()
    w.answers.clear()
    take = f"#ask-{two.id}-take"
    await page.wait_for_selector(take, timeout=5000)
    assert await page.get_attribute(take, "aria-disabled") == "true"
    lab.desk._acted.clear()
    await page.mouse.click(*await lab.at(take))
    await asyncio.sleep(0.2)
    assert w.count("POST", "/take-over") == 0, "a click that was meant for No"
    await lab.go()
    await page.click(take)   # (waits until it can be clicked)
    assert await w.wait(lambda: A in lab.desk._acted, 5), "taken over"
    # it goes then, and the focus to what is said there
    assert await w.until("id => !document.getElementById(id)", take[1:], 5000)
    assert await w.until("id => document.activeElement && document.activeElement.id === id",
                         f"ask-{two.id}-said", 5000)
    # ... after a no: when it may ask again, and a button that lets it
    lab.fresh()
    one, first = await lab.ask(b"version\r")
    await page.wait_for_selector(f"#ask-{one.id}-no")
    await page.click(f"#ask-{one.id}-no")
    assert await first == "denied"
    again = f"#ai-q-{one.token_id}-{A}-ask"
    await page.wait_for_selector(again)
    assert "“ask” may ask again on “Board <1>” at " in await lab.text("#assistants")
    await page.click(again)
    assert await w.wait(lambda: not lab.desk.ask_pauses(), 5)
    assert await w.until("id => !document.getElementById(id)", again[1:], 5000)
    assert await w.until("() => document.activeElement.matches('[data-focus-back]')", None, 3000)
    lab.fresh()


async def same_height(w: Page) -> None:
    """An answered card is as high as it was, whatever it says and however narrow the page is; a
    text that is longer than its place scrolls there, and Take over can be reached."""
    lab, page = Desk(w), w.page
    tops = "() => [...document.querySelectorAll('.ai-request')].map(e => {" \
           "const r = e.getBoundingClientRect(); return [r.top + scrollY, r.height]; })"
    for width in (1300, 390, 320):
        await page.set_viewport_size({"width": width, "height": 900})
        for answer, who, more in (
                ("once", "admin", {}), ("no", "admin", {}),
                ("15min", "ayse.yilmaz-kaya@a-long-name.example.com", {}),
                ("once", "ayse.yilmaz-kaya@a-long-name.example.com",
                 {"down": "could not bind 0.0.0.0:7001: [Errno 98] Address already in use " * 3})):
            lab.fresh()
            one, first = await lab.ask(b"version\r", right="restart" if more else "send")
            two, _second = await lab.ask(b"reboot\r\n", line=C)
            await lab.open(one, two)
            before = await page.evaluate(tops)
            lab.desk.answer(one.id, answer, who)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(first, 5)
            if more:
                one.went, one.did, one.down = True, -1e9, more["down"]
            await page.wait_for_selector(f"#ask-{one.id}-said")
            after = await page.evaluate(tops)
            assert all(abs(a - b) <= 0.5 for x, y in zip(before, after) for a, b in zip(x, y)), (
                width, answer, who, before, after)
            place = await page.evaluate("""id => { const p = document.getElementById(id),
                r = p.parentElement; return [r.scrollWidth - r.clientWidth, r.scrollHeight -
                r.clientHeight, getComputedStyle(r).overflowY]; }""", f"ask-{one.id}-said")
            assert place[0] <= 0 and place[2] == "auto", (width, place)
            if answer != "no":
                await lab.at(f"#ask-{one.id}-take")   # (scrolled to)
                await page.click(f"#ask-{one.id}-take")
                assert await w.wait(lambda: A in lab.desk._acted, 5), (width, who)
    lab.fresh()
    await page.set_viewport_size({"width": 1300, "height": 950})


async def long_text(w: Page) -> None:
    lab, page = Desk(w), w.page
    one, _call = await lab.ask(b"setenv x " + b"0123456789abcdef " * 200, detail="step\n" * 200)
    await lab.open(one)
    ids = [f"ask-{one.id}-{x}" for x in ("text", "hex", "detail")]
    await page.evaluate("ids => { ids.forEach((id, i) => { document.getElementById(id).scrollTop = "
                        "100 + 50 * i; }); document.getElementById(ids[0]).focus(); }", ids)
    lab.desk._note("free", "assistant-token:free", C, "send 1 CAN frame", "done")
    assert await w.until("() => document.getElementById('assistants').textContent"
                         ".includes('send 1 CAN frame')", None, 8000)
    got = await page.evaluate("ids => ids.map(id => document.getElementById(id).scrollTop)", ids)
    assert got == [100, 150, 200], got
    assert await page.evaluate("() => document.activeElement.id") == ids[0]
    lab.fresh()


async def nothing_moves(w: Page) -> None:
    lab, page = Desk(w), w.page
    where = ("() => [...document.querySelectorAll('.topbar a, .topbar button, main button, main a, "
             "main input, tbody tr')].filter(e => e.offsetParent && !e.closest('[id$=-ai]'))"
             ".map(e => { const r = e.getBoundingClientRect(); "
             "return [e.id || e.tagName, Math.round(r.left), Math.round(r.top)]; })")
    for width in (1300, 390):
        await page.set_viewport_size({"width": width, "height": 900})
        for path, there in (("/", "#m-aa11-name"), ("/can", "#can-buses, main table"),
                            ("/settings", "#assistant-tokens")):
            lab.fresh()
            await page.goto(BASE + path)
            await page.wait_for_selector(there)
            await page.wait_for_timeout(600)
            assert not await page.is_visible("#ai-count")
            before = await page.evaluate(where)
            for i in range(3):
                await lab.ask(b"reboot %d\r" % i)
            await page.wait_for_selector("#ai-count.on")
            await page.wait_for_timeout(2300)   # (the lists' next refresh too)
            assert await lab.text("#ai-count") == "3"
            assert "3 actions of assistants wait" in await page.text_content("#ai-ask")
            after = await page.evaluate(where)
            moved = [(a, b) for a, b in zip(before, after) if a != b]
            assert len(before) == len(after) and not moved, (width, path, moved[:4])
    lab.fresh()
    await page.set_viewport_size({"width": 1300, "height": 950})


async def token_made_later(w: Page) -> None:
    lab, page, cfg = Desk(w), w.page, w.app.state.config
    lab.fresh()
    tokens, cfg.assistant_tokens = cfg.assistant_tokens, []
    await page.goto(BASE + "/can/cc33")
    await page.wait_for_selector("#ai-bar", state="attached")
    assert not await page.is_visible("#nav-ai") and not await page.is_visible("#ai-bar")
    now = "() => htmx.trigger(document.body, 'refreshAssistants')"   # (else every 20 s)
    await page.evaluate(now)
    await page.wait_for_timeout(300)
    assert not await page.is_visible("#nav-ai") and not await page.is_visible("#ai-bar")
    cfg.assistant_tokens = tokens
    await lab.ask(b"x")
    await lab.ask(b"y", line=C)
    await page.evaluate(now)
    await page.wait_for_selector("#nav-assistants")
    await page.wait_for_selector("#ai-count.on")
    await page.wait_for_selector("#ai-bar .ai-bar-row")
    assert "1 action waits for your answer" in await lab.text("#ai-bar")
    lab.fresh()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.sleep(0)


CHECKS = [(check, CONFIG, {"can": True}) for check in (
    two_clicks, stands_a_second, page_gets_shorter, one_answer_at_a_time, what_became_of_it,
    same_height, long_text, nothing_moves, token_made_later)]

if __name__ == "__main__":
    run_checks(CHECKS, "the Assistants page and the other pages' part of it")
