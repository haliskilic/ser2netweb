"""A page of the web UI in a real browser (Playwright's Chromium), answered by the app in this
process (tests/_asgi.App): no socket is bound or connected, and a test can change or hold back
any answer.

    async with app_page({"mappings": [...]}) as w:
        w.on("GET", r"/bootenv/jobs/j1", answer)      # the next pages ask `answer` first
        await w.page.goto(BASE + "/")

`answer(request, path)` (async) gives (status, body: JSON, or text) or None for the app's own
answer (w.real). The page has a stand-in WebSocket (window.__ws), as none is served here.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
import urllib.parse

from tests._asgi import App, _close_loggers, cookies

from ser2netweb.web.auth import hash_password

BASE = "http://127.0.0.1:8080"
PASSWORD = "app-page-pass-1"
_HOST = ("127.0.0.1", "127.0.0.1:8080")
# (its messages are the test's: window.__feed, __event in tests/web/test_ui_scripts.py)
_NO_SOCKET = """(() => { window.WebSocket = class { constructor(u) { this.url = u; this.readyState = 1;
  window.__ws = this; setTimeout(() => { if (this.onopen) this.onopen({}); }, 0); } send() {} close() {} }; })();"""


class Page:
    def __init__(self, app: App, page, ctx) -> None:
        self.app, self.page, self.ctx = app, page, ctx
        self.answers: list = []
        self.asked: list[tuple[str, str]] = []
        self.errors: list[str] = []
        self.dialogs: list[str] = []   # the questions the page asked
        self.reply = ""                # what a prompt is answered with
        self.jar: dict[str, str] = {}
        self.csrf = ""

    def on(self, method: str, pattern: str, answer) -> None:
        self.answers.append((method, pattern, answer))

    def count(self, method: str, pattern: str) -> int:
        return sum(1 for m, p in self.asked if m == method and re.search(pattern, p))

    def _cookie(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.jar.items())

    async def _app(self, method, path, headers, fields=None, body=None):
        return await self.app._call(method, path, fields, headers, *_HOST, None, body)

    async def call(self, method: str, path: str, body=None, raw: bytes | None = None):
        """A call as the signed-in page makes it: (status, JSON or text)."""
        st, _h, text = await self._app(method, path, {
            "cookie": self._cookie(), "x-csrf-token": self.csrf, "accept": "application/json",
            "content-type": "application/json" if raw is None else "application/octet-stream"},
            body=raw if raw is not None else None if body is None else json.dumps(body).encode())
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text

    async def real(self, req, path: str):
        """The app's own answer to a request of the page: (status, headers, text)."""
        hdrs = {k: v for k, v in (await req.all_headers()).items()
                if not k.startswith(":") and k != "content-length"}
        hdrs["cookie"] = self._cookie()
        st, h, body = await self._app(req.method, path, hdrs, body=req.post_data_buffer)
        return st, {k: v for k, v in h if k not in ("content-length", "content-encoding")}, body

    async def _route(self, route) -> None:
        req = route.request
        u = urllib.parse.urlsplit(req.url)
        path = u.path + ("?" + u.query if u.query else "")
        self.asked.append((req.method, path))
        got = None
        for method, pattern, answer in self.answers:
            if method == req.method and re.search(pattern, path):
                got = await answer(req, path)
                if got is not None:
                    break
        if got is None:
            st, headers, body = await self.real(req, path)
        else:
            st, body = got
            headers = {"content-type": "text/html" if isinstance(body, str) else "application/json"}
            body = body if isinstance(body, str) else json.dumps(body)
        with contextlib.suppress(Exception):   # (the page went elsewhere meanwhile)
            await route.fulfill(status=st, headers=headers, body=body)

    async def until(self, js: str, arg=None, ms: int = 20000) -> bool:
        from playwright.async_api import Error
        try:
            await self.page.wait_for_function(js, arg=arg, timeout=ms)
            return True
        except Error:
            return False

    async def wait(self, ready, seconds: float = 20) -> bool:
        """Until ready() (a plain function) is true, at most `seconds`."""
        end = asyncio.get_running_loop().time() + seconds
        while not ready():
            if asyncio.get_running_loop().time() > end:
                return False
            await asyncio.sleep(0.02)
        return True

    async def _sign_in(self, lang: str) -> None:
        async def step(method, path, fields=None):
            st, h, body = await self._app(method, path, {"cookie": self._cookie()}, fields)
            self.jar.update({k: v for k, (v, _a) in cookies(h).items()})
            return st, body
        token = r'name="csrf-token" content="([^"]*)"'
        _st, body = await step("GET", "/login")
        got = re.search(token, body)
        assert got, body[:300]
        st, body = await step("POST", "/login", {"username": "admin", "password": PASSWORD,
                                                 "_csrf": got.group(1)})
        assert st in (302, 303), (st, body[:300])
        await step("GET", f"/lang/{lang}?next=/")
        st, body = await step("GET", "/")
        got = re.search(token, body)
        assert st == 200 and got, (st, body[:300])
        self.csrf = got.group(1)


@contextlib.asynccontextmanager
async def app_page(browser, config: dict, lang: str = "en", can: bool = False):
    """`browser`: Playwright's (async API); `can`: the CAN buses are started."""
    app = App({"users": [{"username": "admin", "password_hash": hash_password(PASSWORD),
                          "role": "admin", "pwd_version": 1}],
               "admin_ui": {"request_log": "off"}, **config})
    app.loop.close()   # (everything runs on the test's own loop)
    ctx = await browser.new_context(viewport={"width": 1300, "height": 950})
    page = await ctx.new_page()
    page.set_default_timeout(30000)
    w = Page(app, page, ctx)
    page.on("pageerror", lambda e: w.errors.append(str(e)))

    def answer(d) -> None:   # (each question yes, a prompt with w.reply)
        w.dialogs.append(d.message)
        asyncio.ensure_future(d.accept(w.reply) if d.type == "prompt" else d.accept())
    page.on("dialog", answer)
    try:
        await w._sign_in(lang)
        await page.add_init_script(_NO_SOCKET)
        await ctx.route("**/*", w._route)
        if can:
            await app.state.can.start_all()
        yield w
    finally:
        with contextlib.suppress(Exception):
            await ctx.unroute_all(behavior="ignoreErrors")
        await ctx.close()
        await app.state.supervisor.stop_all()
        await app.state.can.stop_all()
        _close_loggers()
        shutil.rmtree(app.tmp, ignore_errors=True)
