"""The Assistants page, its live parts and REST calls (web/routes/assistants.py, 3.14.0), and
that people win over assistants on the web pages:

- the page, the banner and the link only for operators, and the link only with assistant tokens;
- a request is shown with every byte and nothing of it is markup; answered once; over REST by an
  operator token, never by an assistant token;
- Take over, Keep assistants off, Pause all; what survives a restart; the bar over a console:
  a viewer sees who, neither the bytes nor the buttons;
- the marks on the mapping and CAN rows, and no trace of any of it without assistant tokens;
- an assistant token reserves and releases its own line only;
- typing in a console, a start or a frame from a page ends what the assistant had; a call with a
  token or what the terminal answers by itself doesn't;
- its sessions in the traffic history name it.

The app runs in this process (tests/_asgi.py); the board is a TCP server.

Run:  python tests/web/test_assistants.py
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests._device import FakeDevice
from tests._server import free_port

from ser2netweb import desk as D
from ser2netweb import aitokens
from ser2netweb.config import AppConfig
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.engine.writerhold import WriterHold
from ser2netweb.history.capture import Actor, actor_fields, token_actor
from ser2netweb.web import auth
from ser2netweb.web.routes import assistants
from ser2netweb.web.routes.console import Queries

A, B, C = "m-aa11", "m-bb22", "c-cc33"
UI, API = "/api/assistants", "/api/v1/assistants"
FREE = {r: "free" for r in aitokens.RIGHTS}
ASK = {**{r: "ask" for r in aitokens.ACTING}, "read": "free"}
OPERATOR, VIEWER = "operator-token-" + "x" * 20, "viewer-token-" + "x" * 20


def raw_token(name: str) -> str:
    return f"s2n_{name}-" + "y" * 30


def token(n: int, name: str, rights, lines=(A, C)) -> dict:
    return {"id": f"{n:016x}", "name": name, "sha256": auth.hash_token(raw_token(name)),
            "created": time.time(), "lines": list(lines), "rights": dict(rights)}


def mapping(mid: str, name: str, port: str) -> dict:
    return {"id": mid, "name": name, "enabled": True, "kind": "net", "serial": {"port": port},
            "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()}}


def config(tokens) -> dict:
    return {"users": [{"username": n, "password_hash": "x", "role": r} for n, r in
                      (("ali", "admin"), ("op", "operator"), ("view", "viewer"))],
            "mappings": [mapping("aa11", "Board <1>", "dev-a"), mapping("bb22", "Other", "dev-b")],
            "can_buses": [{"id": "cc33", "name": "Bench", "enabled": True,
                           "adapter": {"backend": "sim", "channel": "bench"}}],
            "api_tokens": [{"id": f"{n:016x}", "name": name, "sha256": auth.hash_token(raw),
                            "role": role, "created": time.time()} for n, name, raw, role in
                           ((0xc1, "ci", OPERATOR, "operator"), (0xc2, "grafana", VIEWER,
                                                                 "viewer"))],
            "assistant_tokens": tokens}


class Lab:
    def __init__(self, app: App) -> None:
        self.app, self.state, self.desk = app, app.state, app.state.desk
        self.board = FakeDevice()

    async def open(self, settings):
        return await self.board.open(settings)

    def cookies(self, user: str) -> str:
        version = next(u.pwd_version for u in self.state.config.users if u.username == user)
        session = auth.issue_session(self.state.config.secret_key, 600, user, version)
        return f"ser2net_session={session}; ser2net_csrf=t0k3n"

    async def web(self, user: str, method: str, path: str, *, headers=None, **fields):
        """(status, text, headers) of a page's request."""
        st, h, text = await self.app._call(
            method, path, fields if method == "POST" else None,
            {"Cookie": self.cookies(user), "X-CSRF-Token": "t0k3n",
             "Accept-Language": "en", **(headers or {})}, "10.0.0.9", "127.0.0.1:8080")
        return st, text, h

    async def rest(self, who: str, method: str, path: str, body=None):
        raw = {"ci": OPERATOR, "grafana": VIEWER}.get(who) or raw_token(who)
        st, h, text = await self.app._call(method, path, None, {"Authorization": f"Bearer {raw}"},
                                           "127.0.0.1", "127.0.0.1:8080", body)
        return st, json.loads(text) if text.startswith("{") else text, h

    def token(self, name: str) -> aitokens.AssistantToken:
        return next(t for t in self.state.config.assistant_tokens if t.name == name)

    def ask(self, name: str, line: str, action: D.Action, **more) -> asyncio.Task:
        return asyncio.ensure_future(self.desk.permit(self.token(name), line, action,
                                                      ip="10.0.0.5", wait_s=20, **more))

    async def waiting(self, n: int = 1) -> list:
        end = time.monotonic() + 5
        while len(self.desk.waiting()) != n:
            assert time.monotonic() < end, self.desk.waiting()
            await asyncio.sleep(0.01)
        return self.desk.waiting()

    async def code(self, name: str, line: str = A, data: bytes = b"x") -> str:
        """What the desk says to an action of a token that needs nobody's yes."""
        try:
            await self.desk.permit(self.token(name), line, D.Action(aitokens.SEND, "send", data),
                                   wait_s=0.01)
        except D.Refused as e:
            return e.code
        return "ok"

    def fresh(self) -> None:
        for line in list(self.desk._lines):
            self.desk._end_line(line, "test", "test")
        self.desk._acted.clear()
        self.desk._noes.clear()
        self.desk._off.clear()
        self.state.config.assistants_kept_off.clear()
        self.state.config.assistants_paused = False

    def audited(self, action: str) -> list[dict]:
        return [r for r in self.state.read_audit() if r["action"] == action]


# ---------------------------------------------------------------- without the app
def test_terminal() -> None:
    # an answer comes once for each query, whatever stands around it or cuts it
    for query, by_itself in (
            (b"\x1b[6n", b"\x1b[24;80R"), (b"\x1b[?6n", b"\x1b[?24;80R"), (b"\x1b[c", b"\x1b[?1;2c"),
            (b"\x1b[0c", b"\x1b[?1;2c"), (b"\x1bZ", b"\x1b[?1;2c"), (b"\x1b[>c", b"\x1b[>0;276;0c"),
            (b"\x1b[5n", b"\x1b[0n"), (b"\x1b[?2004$p", b"\x1b[?2004;1$y"),
            (b"\x1b[18t", b"\x1b[8;24;80t"), (b"\x1b]11;?\x1b\\", b"\x1b]11;rgb:0000/0000/0000\x1b\\"),
            (b"\x1b]10;?\x07", b"\x1b]10;rgb:ff/ff/ff\x07"), (b"\x1bP$qm\x1b\\", b"\x1bP1$r0m\x1b\\"),
            (b"\x1b[6n\x1b[c", b"\x1b[24;80R\x1b[?1;2c"), (b"\x1b[?25;1004h", b"\x1b[I")):
        for cut in range(len(query) + 1):
            q = Queries()
            assert not q.answered(by_itself), ("nobody asked", by_itself)
            q.sent(b"\x1b[2Jlogin: " + query[:cut])
            q.sent(query[cut:] + b"\x1b[0m$ ")
            assert q.answered(by_itself), (query, cut)
            assert q.answered(by_itself) == (by_itself == b"\x1b[I"), "one answer each"
    q = Queries()
    q.sent(b"\x1b[?1004h\x1b[I and \x1b[?25l")
    assert q.answered(b"\x1b[O") and q.answered(b"\x1b[I")
    q.sent(b"\x1b[?1004l")
    assert not q.answered(b"\x1b[I")
    # keys, also where a query waits for its answer; Shift+F3 and Ctrl+F3 look like one
    q.sent(b"\x1b[c\x1b[5n\x1b]11;?\x07\x1b[?1c\x1b[8;24;80t\x1b]0;title\x07" + b"x" * 1000)
    for typed in (b"a", b"\r", b"\x03", b"\x1b", b"\x1b[A", b"\x1bOR", b"\x1b[3~", b"\x1b[200~",
                  b"\x1b[0nls", b"ls\x1b[0n", b"\x1b[24;80", b"", b"\x1b[<0;3;4M", b"\x1b[1;2R",
                  b"\x1b[1;5R", b"\x1b[24;80R", b"\x1b[8;24;80t", b"\x1b[0n\x1b[0n"):
        assert not q.answered(typed), typed
    assert q.answered(b"\x1b[0n") and q.answered(b"\x1b[?1;2c"), "those still wait"
    with mock.patch("ser2netweb.web.routes.console.QUERY_S", 0):
        q.sent(b"\x1b[6n")
    assert not q.answered(b"\x1b[1;2R"), "an answer comes at once"
    a = token_actor("ali (assistant-token:rig 1)")
    assert actor_fields(a) == {"auth": "token", "assistant": "rig 1"} and a == \
        "ali (assistant-token:rig 1)", actor_fields(a)
    for other in ("ali", "api-token:ci", "assistant-token:", "x assistant-token:rig"):
        assert not isinstance(token_actor(other), Actor), other
    assert D.shown_text("a\u202eb\x1b\n\u200bç") == "a\\u202eb\\u001b\n\\u200bç"
    print("a terminal's own answers are not typing; a session's token by name  OK")


# ---------------------------------------------------------------- the page
async def test_page(lab: Lab) -> None:
    for path in ("/assistants", f"{UI}/panel", f"{UI}/banner"):
        assert (await lab.web("view", "GET", path))[0] == 403, path
        assert (await lab.web("op", "GET", path))[0] == 200, path
    home = (await lab.web("op", "GET", "/"))[1]
    assert 'href="/assistants"' in home and 'id="ai-ask"' in home
    # (the count has its place in the bar without a request too, and nothing above the page's rest)
    bar, rest = home.split("</header>", 1)
    assert 'id="ai-count"' in bar and "ai-ask" not in rest.replace("refreshAssistants", "")
    home = (await lab.web("view", "GET", "/"))[1]
    assert "/assistants" not in home and "ai-ask" not in home and "nav-ai" not in home
    for path in (f"{UI}/pause", f"{UI}/resume", f"{UI}/approvals/x", f"{UI}/lines/{A}/take-over"):
        assert (await lab.web("view", "POST", path))[0] == 403, path
        st, text, _h = await lab.web("op", "POST", path, headers={"X-CSRF-Token": "other"})
        assert st == 403 and "CSRF" in text, (path, st)
    st, text, h = await lab.web("op", "GET", f"{UI}/panel")
    again = await lab.web("op", "GET", f"{UI}/panel",
                          headers={"X-Content-Hash": header(h, "x-content-hash") or "?"})
    assert again[0] == 204, "an unchanged page is not sent again"
    print("page: operators only, a link where there are assistant tokens, 204 unchanged  OK")


async def test_open(lab: Lab) -> None:
    """Where nobody has to sign in, whoever reaches the pages can answer: they say so."""
    ui, form = lab.state.config.admin_ui, "/settings/assistant-tokens/new"
    pages = [("op", f"{UI}/panel"), ("ali", f"{UI}/panel"), ("op", form), ("ali", form),
             ("ali", "/settings")]
    for login, role, said in ((True, "admin", False), (False, "viewer", False),
                              (False, "operator", True), (False, "admin", True)):
        ui.require_login, ui.anonymous_role = login, role
        for user, path in pages:
            st, text, _h = await lab.web(user, "GET", path)
            assert st == 200 and text.count('id="ask-open"') == said, (login, role, user, path)
            if said:
                note = text.split('id="ask-open"')[1].split("</div>")[0]
                assert "anybody who reaches the web UI can say yes" in note, note
                assert ('href="/settings#access"' in note) == (user == "ali"), (user, path)
        st, _h, _t = await lab.app._call("GET", f"{UI}/panel", None, {}, "10.0.0.5",
                                         "127.0.0.1:8080")
        assert (st == 200) == said, "as true as it is said"
    ui.require_login, ui.anonymous_role = True, "viewer"
    text = (await lab.web("op", "GET", "/settings"))[1]
    assert 'id="dt-assistants" href="/assistants"' in text and "ask-open" not in text
    print("a web UI without a login: the pages say who can answer  OK")


NASTY = b"<b>rm -rf /</b>\r\n\x00\xff\xe2\x80\xae"


async def test_approve(lab: Lab) -> None:
    lab.fresh()
    act = D.Action(aitokens.SEND, "send 22 <i>bytes</i>\u202e", NASTY, "1. <u>step</u>\u202e")
    task = lab.ask("shy", A, act)
    (ask,) = await lab.waiting()
    _st, page, _h = await lab.web("op", "GET", f"{UI}/panel")
    for raw in ("<b>rm", "<i>", "<u>", "\u202e", "Board <1>"):
        assert raw not in page, raw
    assert "&lt;b&gt;rm -rf /&lt;/b&gt;" in page and NASTY.hex(" ") in page, "every byte is shown"
    assert "\\u202e" in page and "“shy” wants to send to “Board &lt;1&gt;”" in page
    assert re.search(r'id="ask-%s-once"' % ask.id, page) and "22 bytes" in page, len(NASTY)
    assert lab.desk.marks("m") == {"aa11": {"name": "shy", "asks": True, "off": False}}
    assert "AI: shy asks" in (await lab.web("op", "GET", "/api/status"))[1]
    banner = (await lab.web("op", "GET", f"{UI}/banner"))[1]
    assert banner.startswith("1 action of an assistant waits for your answer<span "), banner
    assert re.search(r'id="ai-count"[^>]* hx-swap-oob="true">1</span>', banner), banner
    # its buttons do nothing until the page's script says so, and all three are switched off
    # while an answer is on its way
    buttons = re.findall(r'<button [^>]*id="ask-%s-[^>]*>' % ask.id, page)
    assert len(buttons) == 3, buttons
    for b in buttons:
        assert 'aria-disabled="true"' in b and \
            f'hx-disabled-elt="#ask-{ask.id}-answers button"' in b, b
    assert f'id="ask-{ask.id}-answers"' in page and f'data-guard="{ask.id} send"' in page
    # nobody but a person: not the token itself, not another one, not a viewer
    path = f"{API}/approvals/{ask.id}"
    for who in ("shy", "free", "grafana"):
        st, got, _h = await lab.rest(who, "POST", path, {"answer": "once"})
        assert st == 403 and not task.done(), (who, st, got)
        assert (await lab.rest(who, "GET", API))[0] == 403, who
    st, _t, _h = await lab.web("op", "POST", f"{UI}/approvals/{ask.id}", answer="maybe")
    assert st == 400 and not task.done()
    st, _t, h = await lab.web("op", "POST", f"{UI}/approvals/{ask.id}", answer="once")
    assert st == 200 and "refreshAssistants" in (header(h, "hx-trigger") or ""), (st, h)
    await asyncio.wait_for(task, 5)
    st, text, _h = await lab.web("ali", "POST", f"{UI}/approvals/{ask.id}", answer="no")
    assert st == 409 and re.fullmatch(r"Your answer came too late: this request already had one\. "
                                      r"Allowed by op at \d\d:\d\d:\d\d\. It went out\.", text), text
    (record,) = lab.audited("assistant_approve")
    assert record["user"] == "op" and "asked by assistant-token:shy" in record["detail"], record
    # once is once: the same action asks again; 15 minutes: over REST, and what it covers
    task = lab.ask("shy", A, act)
    (ask,) = await lab.waiting()
    st, got, _h = await lab.rest("ci", "GET", API)
    assert st == 200 and got["approvals"][0]["data"] == NASTY.hex() and not got["paused"], got
    assert got["approvals"][0]["id"] == ask.id and got["activity"][0]["result"] == "asked"
    st, got, _h = await lab.rest("ci", "POST", f"{API}/approvals/{ask.id}", {"answer": 1})
    assert (st, got["error"]) == (400, "validation"), got
    st, got, _h = await lab.rest("ci", "POST", f"{API}/approvals/{ask.id}", {"answer": "15min"})
    assert (st, got) == (200, {"id": ask.id, "answer": "15min"}), (st, got)
    await asyncio.wait_for(task, 5)
    assert await lab.code("shy", A, b"another") == "ok"
    assert await lab.code("shy", C, b"another") == "waiting", "another line asks"
    assert (await lab.rest("ci", "POST", f"{API}/approvals/nosuch", {"answer": "no"}))[0] == 404
    # no: refused, and said so
    (ask,) = await lab.waiting()
    task = lab.ask("shy", C, ask.action)
    await asyncio.sleep(0.05)
    assert (await lab.web("op", "POST", f"{UI}/approvals/{ask.id}", answer="no"))[0] == 200
    with contextlib.suppress(D.Refused):
        await asyncio.wait_for(task, 5)
        raise AssertionError("refused by a person, but it went on")
    print("requests: every byte shown and escaped; a person's answer only; once, 15 min, no  OK")


async def test_answered(lab: Lab) -> None:
    """A request that has its answer stays where it stood, with who, when and what became of it;
    whoever answers it too learns that, and can take the line over there."""
    lab.fresh()
    lab.desk._over.clear()
    act, two = (D.Action(aitokens.SEND, f"send {i}", b"%d" % i) for i in (1, 2))

    async def card(ask, user="op", lang="en"):
        page = (await lab.web(user, "GET", f"{UI}/panel", headers={"Accept-Language": lang}))[1]
        parts = re.split(r'(?=<article )', page.split('id="ai-work-title"')[0])[1:]
        ids = [re.search(r'id="ask-(\w+)"', x)[1] for x in parts]
        return ids, dict(zip(ids, parts)).get(ask.id, ""), page

    async def late(ask, **more):
        st, got, _h = await lab.rest("ci", "POST", f"{API}/approvals/{ask.id}", {"answer": "no"})
        assert (st, got["error"]) == (409, "answered") and abs(got["at"] - time.time()) < 30, got
        assert {k: got[k] for k in more} == more, got
    task, other = lab.ask("shy", A, act, record=False), lab.ask("shy", A, two)
    first, second = await lab.waiting(2)
    lab.state.config.get_mapping("aa11").name = "Renamed"
    ids, text, page = await card(first)
    assert ids == [first.id, second.id] and "to “Renamed”" in text, "the line's name of now"
    assert (await lab.rest("ci", "GET", API))[1]["approvals"][0]["line_name"] == "Renamed"
    assert (await lab.web("op", "POST", f"{UI}/approvals/{first.id}", answer="once"))[0] == 200
    await asyncio.wait_for(task, 5)
    ids, text, page = await card(first)
    assert ids == [first.id, second.id], "it stays above the other one"
    assert re.search(r"Allowed by you at \d\d:\d\d:\d\d\.</p>", text), text
    assert "approvals/" not in text and text.count('<span class="btn">') == 3, "no button, its room"
    assert '<span class="tag tag-warn">1</span>' in page, "one waits"
    assert "Allowed by op at" in (await card(first, "ali"))[1]
    await late(first, answer="once", by="op", went=None)
    lab.desk.done(lab.token("shy"), A, act, went=True)
    text = (await card(first))[1]
    assert "It went out.</p>" in text and f"/lines/{A}/take-over" in text and \
        f'data-guard="{first.id} take"' in text and 'aria-disabled="true"' in text, text
    assert re.search(r"\d\d:\d\d:\d\d: sen izin verdin\. Gönderildi\.",
                     (await card(first, lang="tr"))[1])
    st, text, _h = await lab.web("ali", "POST", f"{UI}/approvals/{first.id}", answer="no")
    assert st == 409 and text.endswith("It went out."), text
    # Take over is there while there is something to take: not once a person has the line, or
    # assistants are kept off it or paused
    lab.desk._acted[A] = D._Acted(lab.desk._now(), "op", "took over")
    text = (await card(first))[1]
    assert "take-over" not in text and "data-guard" not in text and "It went out." in text, text
    lab.desk._acted.clear()
    lab.desk._off[A] = D.KeptOff("op", 0, float("inf"))
    assert "take-over" not in (await card(first))[1]
    lab.desk._off.clear()
    lab.desk._pause_now = True
    assert "take-over" not in (await card(first))[1]
    lab.desk._pause_now = False
    assert "take-over" in (await card(first))[1]
    await late(first, went=True)
    # a no; one that was withdrawn; one that nobody answered
    assert (await lab.web("op", "POST", f"{UI}/approvals/{second.id}", answer="no"))[0] == 200
    with contextlib.suppress(D.Refused):
        await other
    text = (await card(second))[1]
    assert "Refused by you at" in text and "take-over" not in text, text
    await late(second, answer="no", by="op", went=None)
    lab.fresh()
    third = lab.ask("shy", A, two)
    (ask,) = await lab.waiting()
    lab.desk.withdraw(lab.token("shy").id, A, two)
    with contextlib.suppress(D.Refused):
        await third
    assert "Withdrawn at" in (await card(ask))[1]
    ask.state = D.EXPIRED
    assert "Nobody answered in time" in (await card(ask))[1]
    # how much of it went out: what a program is told too
    lab.desk._over[first.id].fate, lab.desk._over[first.id].outcome = D.Fate(3, 7, "byte"), "3 of 7"
    assert "A part of it went out: 3 of 7 bytes.</p>" in (await card(first))[1]
    await late(first, outcome="3 of 7")
    assert (await lab.rest("ci", "POST", f"{API}/approvals/{ask.id}", {"answer": "no"}))[0] == 404
    # nothing went out: nothing to take over; without a login nobody knows who it was
    ask.state, ask.answer, ask.by, ask.went = D.USED, "15min", "(no login)", False
    text = (await card(ask))[1]
    assert "Allowed for 15 minutes by someone without a login at" in text and \
        "Nothing went out.</p>" in text and "take-over" not in text, text
    lab.state.config.get_mapping("aa11").name = "Board <1>"
    lab.desk._over.clear()
    print("answered requests: they stay a moment, who and what became of it, take over  OK")


async def test_pause_after_no(lab: Lab) -> None:
    """After a person's no the page and the line's bar say when the token may ask again, and an
    operator can let it ask at once; "Let assistants on again" does too."""
    async def no(line=A, n=1):
        for i in range(n):
            task = lab.ask("shy", line, D.Action(aitokens.SEND, f"send {i}", b"%d" % i))
            (ask,) = await lab.waiting()
            assert (await lab.web("op", "POST", f"{UI}/approvals/{ask.id}", answer="no"))[0] == 200
            with contextlib.suppress(D.Refused):
                await task
            key = (lab.token("shy").id, line)
            if i < n - 1:   # (a minute later)
                lab.desk._noes[key] = dataclasses.replace(lab.desk._noes[key], until=0.0)

    async def seen(user="op", line=A, lang="en"):
        head = {"Accept-Language": lang}
        page = (await lab.web("op", "GET", f"{UI}/panel", headers=head))[1]
        bar = (await lab.web(user, "GET", f"{UI}/lines/{line}/bar", headers=head))[1]
        return page, bar
    lab.fresh()
    page, bar = await seen()
    for text in (page, bar):
        assert "may ask again" not in text and "ask-again" not in text
    await no()
    token = lab.token("shy").id
    page, bar = await seen()
    says = re.compile(r"“shy” may ask again on “Board &lt;1&gt;” at \d\d:\d\d:\d\d: a person said no\.")
    assert says.search(page) and says.search(bar), bar
    assert f'id="ai-q-{token}-{A}-ask"' in page and f'{{"token": "{token}"}}' in page
    assert f'hx-post="{UI}/lines/{A}/ask-again"' in bar and ">Ask again now</button>" in bar
    page, bar = await seen("view", lang="tr")
    assert re.search(r"“shy”, “Board &lt;1&gt;” hattında \d\d:\d\d:\d\d olunca yeniden sorabilir: bir kişi "
                     r"izin vermedi\.", bar) and "<button" not in bar, bar
    assert "Şimdi sorabilsin" in page and "Şimdilik soramayanlar" in page
    assert "may ask again" not in (await seen(line=C))[1], "another line's"
    st, got, _h = await lab.rest("ci", "GET", API)
    (p,) = got["asks_paused"]
    assert (p["token"], p["line"], p["line_name"], p["noes"]) == ("shy", A, "Board <1>", 1) \
        and 50 < p["until"] - time.time() <= 60, p
    # nobody but an operator, on this server's own page
    path = f"{UI}/lines/{A}/ask-again"
    assert (await lab.web("view", "POST", path))[0] == 403
    assert (await lab.web("op", "POST", path, headers={"X-CSRF-Token": "other"}))[0] == 403
    assert lab.desk.ask_pauses()
    st, _t, h = await lab.web("op", "POST", path, token="0" * 16)
    assert st == 200 and lab.desk.ask_pauses(), "another token's"
    st, _t, h = await lab.web("op", "POST", path, token=token)
    assert st == 200 and header(h, "x-notice") and not lab.desk.ask_pauses()
    assert await lab.code("shy", A, b"0") == "waiting", "the very same action too"
    assert lab.audited("assistant_ask_again")[-1]["user"] == "op"
    assert "may ask again" in (await seen())[0], "in the last actions"
    # three in a row: 10 minutes; let on again lifts it, over REST too
    lab.fresh()
    await no(n=3)
    assert "a person said no 3 times in a row." in (await seen())[1]
    assert (await lab.rest("shy", "DELETE", f"{API}/kept-off/{A}"))[0] == 403
    assert lab.desk.ask_pauses()[0].noes == 3
    st, got, _h = await lab.rest("ci", "DELETE", f"{API}/kept-off/{A}")
    assert (st, got["kept_off"]) == (200, False) and not lab.desk.ask_pauses(), got
    # not said where nobody asks anyway
    await no()
    await lab.web("op", "POST", f"{UI}/lines/{A}/keep-off", hours="1")
    assert "ask-again" not in (await seen())[1]
    await lab.web("op", "POST", f"{UI}/lines/{A}/let-on")
    assert not lab.desk.ask_pauses() and "ask-again" not in "".join(await seen())
    lab.fresh()
    print("the pause after a no: said on the page and in the bar, and a person can end it  OK")


async def test_more_rights(lab: Lab) -> None:
    """An action that needs two rights says both; "15 minutes" only counts for the kind that was
    on the screen."""
    lab.fresh()
    both = D.Action(aitokens.CONTROL, "reset, then send 1 byte", b" ", also=(aitokens.SEND,))
    task = lab.ask("shy", A, both)
    (ask,) = await lab.waiting()
    page = (await lab.web("op", "GET", f"{UI}/panel"))[1]
    assert "wants to switch control lines of" in page and '"right": "control"' in page
    for text in ("This action also sends to the line. “Allow once” covers all of it.",
                 "switch this line’s control lines (a reset, a BREAK) without asking again. "
                 "What the heading doesn’t name is asked again."):
        assert text in page, text
    page = (await lab.web("op", "GET", f"{UI}/panel", headers={"Accept-Language": "tr"}))[1]
    assert "Bu işlem hatta veri de gönderir. “Bir kez izin ver” hepsini kapsar." in page
    st, got, _h = await lab.rest("ci", "GET", API)
    assert got["approvals"][0]["rights"] == ["control", "send"], got["approvals"]
    # somebody allows resets for 15 minutes elsewhere: this one now asks for sending
    reset = lab.ask("shy", A, D.Action(aitokens.CONTROL, "reset"))
    other = next(a for a in await lab.waiting(2) if a.id != ask.id)
    path = f"{UI}/approvals"
    assert (await lab.web("op", "POST", f"{path}/{other.id}", answer="15min",
                          right="control"))[0] == 200
    await asyncio.wait_for(reset, 5)
    st, text, _h = await lab.web("ali", "POST", f"{path}/{ask.id}", answer="15min",
                                 right="control")
    assert st == 409 and "read it again" in text and not task.done(), (st, text)
    st, got, _h = await lab.rest("ci", "POST", f"{API}/approvals/{ask.id}",
                                 {"answer": "15min", "right": "control"})
    assert (st, got["error"]) == (409, "changed") and not task.done(), got
    page = (await lab.web("op", "GET", f"{UI}/panel"))[1]
    assert "wants to send to" in page and "This action also switches control lines." in page
    assert (await lab.web("ali", "POST", f"{path}/{ask.id}", answer="once",
                          right="send"))[0] == 200
    await asyncio.wait_for(task, 5)
    print("an action with two rights: both said, in both languages; 15 minutes for the kind "
          "that was shown  OK")


# ---------------------------------------------------------------- lines, pause, marks
async def test_lines(lab: Lab) -> None:
    lab.fresh()
    st, got, _h = await lab.rest("free", "POST", f"{API}/reservations/{A}",
                                 {"reason": "<img src=x>\u202e flash", "minutes": 30})
    assert st == 200 and (got["token"], got["asked_for"]) == ("free", True), (st, got)
    assert 29 * 60 < got["until"] - time.time() < 30 * 60 + 0.1, got   # (it is rounded)
    for who, line, want in (("free", B, (403, 404)), ("shy", A, (409,)), ("ci", A, (400,)),
                            ("grafana", A, (403,))):
        st, bad, _h = await lab.rest(who, "POST", f"{API}/reservations/{line}", {})
        assert st in want, (who, line, st, bad)
    for body in ({"minutes": "5"}, {"minutes": -1}, {"minutes": True}, {"reason": 5}, []):
        assert (await lab.rest("free", "POST", f"{API}/reservations/{A}", body))[0] == 400, body
    st, bad, _h = await lab.rest("shy", "DELETE", f"{API}/reservations/{A}")
    assert (st, bad.get("released")) == (200, False) and lab.desk.reservation(A), bad
    assert await lab.code("free") == "ok"
    # the page, the rows and the bar
    page = (await lab.web("op", "GET", f"{UI}/panel"))[1]
    assert "&lt;img" in page and "<img" not in page and f'id="ai-w-{A}-take"' in page
    rows = (await lab.web("op", "GET", "/api/status"))[1]
    assert re.search(r'<a class="tag tag-ai" id="[^"]+-ai" href="/assistants"[^>]*>AI: free<', rows)
    rows = (await lab.web("view", "GET", "/api/status"))[1]
    assert re.search(r'<span class="tag tag-ai" id="[^"]+-ai"[^>]*>AI: free<', rows)
    bar = (await lab.web("op", "GET", f"{UI}/lines/{A}/bar"))[1]
    assert "AI: free" in bar and "&lt;img" in bar and 'id="ai-bar-take"' in bar and \
        "Last sent by free" in bar and "<code" in bar, bar
    seen = (await lab.web("view", "GET", f"{UI}/lines/{A}/bar"))[1]
    assert "AI: free" in seen and "<button" not in seen and "Last sent" not in seen, seen
    assert (await lab.web("op", "GET", f"{UI}/lines/m-gone/bar"))[0] == 286
    for path, line, with_bar in (("/api/mappings/aa11/console-view", A, True),
                                 ("/can/cc33", C, True),
                                 ("/api/mappings/bb22/console-view", B, False)):
        st, text, _h = await lab.web("op", "GET", path)
        assert st == 200 and (f'{UI}/lines/{line}/bar"' in text) == with_bar, (path, st)
        assert (f'id="ai-bar" hidden hx-get="{UI}/lines/{line}/bar?off=1"' in text) != with_bar
    # take over: theirs ends; then a minute for the person
    st, _t, h = await lab.web("op", "POST", f"{UI}/lines/{A}/take-over")
    assert st == 200 and header(h, "x-notice"), h
    assert lab.desk.reservation(A) is None and await lab.code("free") == "taken_over"
    assert "op works here" in (await lab.web("view", "GET", f"{UI}/lines/{A}/bar"))[1]
    st, got, _h = await lab.rest("free", "POST", f"{API}/reservations/{A}", {})
    assert (st, got["error"]) == (409, "taken_over") and got["retry_s"] > 50, got
    # kept off: for some hours, for good
    lab.fresh()
    for hours, status in (("1", 200), ("8", 200), ("5", 400), ("", 400), ("0", 200)):
        st, _t, _h = await lab.web("op", "POST", f"{UI}/lines/{A}/keep-off", hours=hours)
        assert st == status, (hours, st)
    assert await lab.code("free") == "kept_off"
    saved = AppConfig.from_dict(json.load(open(lab.state.store.path, encoding="utf-8")))
    assert saved.assistants_kept_off == {A: 0}, saved.assistants_kept_off
    page = (await lab.web("op", "GET", f"{UI}/panel"))[1]
    assert f'id="ai-o-{A}-on"' in page and "until someone lets them on again" in page
    assert "AI kept off" in (await lab.web("view", "GET", "/api/status"))[1]
    assert 'id="ai-bar-let-on"' in (await lab.web("op", "GET", f"{UI}/lines/{A}/bar"))[1]
    assert (await lab.web("op", "POST", f"{UI}/lines/{A}/let-on"))[0] == 200
    assert await lab.code("free") == "ok"
    st, got, _h = await lab.rest("ci", "PUT", f"{API}/kept-off/{C}", {"hours": 2})
    assert st == 200 and got["kept_off"] and got["until"] > time.time() + 7000, got
    assert "AI kept off" in (await lab.web("op", "GET", "/api/can/table"))[1]
    assert (await lab.rest("free", "DELETE", f"{API}/kept-off/{C}"))[0] == 403
    assert (await lab.rest("ci", "DELETE", f"{API}/kept-off/{C}"))[1]["kept_off"] is False
    for method, path in (("PUT", "kept-off/m-gone"), ("DELETE", "reservations/m-gone")):
        assert (await lab.rest("ci", method, f"{API}/{path}"))[0] == 404, path
    st, got, _h = await lab.rest("ci", "DELETE", f"{API}/reservations/{A}")
    assert (st, got["released"]) == (200, True) and await lab.code("free") == "taken_over", got
    # pause: at once, for all, kept in config.json
    lab.fresh()
    assert (await lab.web("op", "POST", f"{UI}/pause"))[0] == 200
    assert await lab.code("free") == "paused" and await lab.code("shy", C) == "paused"
    assert json.load(open(lab.state.store.path, encoding="utf-8"))["assistants_paused"] is True
    page = (await lab.web("op", "GET", f"{UI}/panel"))[1]
    assert 'id="ai-resume"' in page and 'id="ai-pause"' not in page
    assert (await lab.rest("free", "POST", f"{API}/resume"))[0] == 403
    st, got, _h = await lab.rest("ci", "POST", f"{API}/resume")
    assert (st, got) == (200, {"paused": False}) and await lab.code("free") == "ok", got
    print("lines: reserve, take over, keep off, pause; bar and marks show it  OK")


# ---------------------------------------------------------------- people win
async def console(lab: Lab, user: str, *typed: bytes, say: bytes = b"") -> None:
    """A console of the board: what is typed arrives there."""
    await lab.app.console("aa11", lab.cookies(user), lab.board, *typed, say=say)


async def test_people(lab: Lab) -> None:
    lab.fresh()
    mine = lab.token("free")

    def reserve(line: str = A) -> None:
        lab.fresh()
        lab.desk.reserve(mine, line, "", 0)
    reserve()
    await console(lab, "op", b"\x1b[24;80R", say=b"login: \x1b[6n")
    assert lab.desk.reservation(A) is not None and await lab.code("free") == "ok", \
        "a terminal's own answer is nobody's act"
    await console(lab, "op", b"\x1b[1;2R", say=b"\x1b[?1004h$ ")
    assert lab.desk.reservation(A) is None, "Shift+F3: nobody asked for the cursor's position"
    reserve()
    await console(lab, "op", b"l")
    assert lab.desk.reservation(A) is None and await lab.code("free") == "taken_over"
    # a page's restart, a saved form; the same over REST isn't a person's
    reserve()
    assert (await lab.rest("ci", "POST", "/api/v1/mappings/aa11/restart"))[0] < 300
    assert lab.desk.reservation(A) is not None
    st, text, _h = await lab.web("op", "POST", "/api/mappings/aa11/restart")
    assert st == 200 and lab.desk.reservation(A) is None, (st, text[:200])
    # a frame sent from the CAN bus's page
    reserve(C)
    st, got, _h = await lab.rest("ci", "POST", "/api/v1/can/buses/cc33/send",
                                 {"frames": [{"id": "123", "data": "01"}]})
    assert st < 300 and lab.desk.reservation(C) is not None, (st, got)
    st, _h, text = await lab.app._call(
        "POST", "/api/can/buses/cc33/send", None, {"Cookie": lab.cookies("op"),
                                                   "X-CSRF-Token": "t0k3n"},
        "10.0.0.9", "127.0.0.1:8080", {"frames": [{"id": "123", "data": "01"}]})
    assert st < 300 and lab.desk.reservation(C) is None, (st, text)
    print("people: a key typed, a restart end what the assistant had; a terminal's answer and "
          "a REST token don't  OK")


async def test_nothing_went(lab: Lab) -> None:
    """A call that was allowed and then sent nothing doesn't keep the line, and says so."""
    lab.fresh()
    st, got, _h = await lab.rest("free", "POST", "/api/v1/can/buses/cc33/send?wait=2",
                                 {"frames": [{"id": "123", "data": "01"}]})   # (it only listens)
    assert st == 200 and got["results"][0]["result"] not in ("sent", "failed", "queued"), got
    last = lab.desk.activity[-1]
    assert last.result == "not_done" and "nothing went out" in last.what, last
    assert lab.desk.reservation(C) is None
    page = (await lab.web("op", "GET", f"{UI}/panel"))[1]
    assert re.search(r'<span class="warn-text">not done</span>', page)
    # a serial line whose port somebody else's job holds, and one of its own (just beginning)
    runner = lab.state.supervisor.get_runner("aa11")
    for label, code, result in (("a job of ali", "in_use", "refused:in_use"),
                                ("exchange (assistant-token:free)", "busy", "not_done")):
        hold = WriterHold(label, job="0123456789abcdef")
        assert runner.hold_writers(hold) is None
        try:
            st, got, _h = await lab.rest("free", "POST", "/api/v1/mappings/aa11/exchange",
                                         {"text": "ver", "timeout_s": 1})
        finally:
            runner.release_writers(hold)
        assert (st, got["error"]) == (409, code) and lab.desk.reservation(A) is None, (st, got)
        assert lab.desk.activity[-1].result == result, lab.desk.activity[-1]
        assert code == "busy" or label in got["detail"] and "retry_s" not in got, got
    print("nothing went out: the line is free at once, the last actions say so  OK")


async def test_history(lab: Lab) -> None:
    """The exchange of an assistant token names it in the traffic history's sessions."""
    lab.fresh()
    lab.board.echo = True
    st, got, _h = await lab.rest("free", "POST", "/api/v1/mappings/aa11/exchange",
                                 {"text": "ver", "until": {"delimiter": "\\r"}})
    assert st == 200, (st, got)
    end = time.monotonic() + 10
    while True:   # (the writer keeps up in its own time)
        st, got, _h = await lab.rest("grafana", "GET", f"/api/v1/history/{A}/sessions")
        mine = [x for x in got.get("sessions", ()) if x.get("assistant")]
        if mine or time.monotonic() > end:
            break
        await asyncio.sleep(0.1)
    assert mine and (mine[0]["assistant"], mine[0]["auth"], mine[0]["user"]) == (
        "free", "token", "assistant-token:free"), (st, got)
    assert all("assistant" not in x for x in got["sessions"] if x["user"] in ("op", "ali")), got
    last = lab.desk.last_sent(A)
    assert last is not None and last.data.startswith(b"ver") and last.name == "free", last
    print("history: a session names the assistant; the last thing it sent  OK")


async def scenario(app: App) -> None:
    lab = Lab(app)
    await lab.board.start()
    await app.state.history.start()
    with mock.patch.object(serial_io, "open_serial", lab.open), \
            mock.patch.object(serial_link, "open_serial", lab.open, create=True):
        for m in app.state.config.mappings:
            await app.state.supervisor.apply_mapping(m)
        await app.state.can.apply(list(app.state.config.can_buses))
        end = time.monotonic() + 10
        while lab.board.opens < 2:
            assert time.monotonic() < end, "the boards were not opened"
            await asyncio.sleep(0.01)
        try:
            await test_page(lab)
            await test_open(lab)
            await test_approve(lab)
            await test_answered(lab)
            await test_pause_after_no(lab)
            await test_more_rights(lab)
            await test_lines(lab)
            await test_people(lab)
            await test_nothing_went(lab)
            await test_history(lab)
        finally:
            lab.desk.close()
            await app.state.supervisor.stop_all()
            await app.state.can.stop_all()
            await app.state.history.close()
            with contextlib.suppress(Exception):
                lab.board.server.close()


async def test_without(app: App) -> None:
    """No assistant token: the pages look as they did, and ask now and then whether there is one,
    so that the link and the bars come without a reload; the page itself says so."""
    lab = Lab(app)
    ask = f'<span id="nav-ai" hidden hx-get="{UI}/banner?off=1" hx-trigger="every 20s'
    bar = f'<div id="ai-bar" hidden hx-get="{UI}/lines/{A}/bar?off=1" hx-trigger="every 20s'
    for path in ("/", "/api/status", "/settings"):
        text = (await lab.web("ali", "GET", path))[1]
        assert 'href="/assistants"' not in text and "ai-bar" not in text and "tag-ai" not in text, \
            path
        assert (ask in text) == (path != "/api/status") and "every 3s" not in text, path
        assert "nav-ai" not in (await lab.web("view", "GET", path))[1], path
    assert bar in (await lab.web("op", "GET", "/api/mappings/aa11/console-view"))[1]
    for path in (f"{UI}/banner?off=1", f"{UI}/lines/{A}/bar?off=1"):
        assert (await lab.web("op", "GET", path))[0] == 204, path
    app.state.config.assistant_tokens = AppConfig.from_dict(
        config([token(1, "free", FREE)])).assistant_tokens
    st, text, _h = await lab.web("op", "GET", f"{UI}/banner?off=1")
    assert st == 200 and 'href="/assistants"' in text and "every 3s" in text, text
    st, text, _h = await lab.web("op", "GET", f"{UI}/lines/{A}/bar?off=1")
    assert st == 200 and "every 2s" in text and "hidden" not in text, text
    assert (await lab.web("op", "GET", f"{UI}/lines/{B}/bar?off=1"))[0] == 204
    app.state.config.assistant_tokens = []
    assert "no assistant tokens yet" in (await lab.web("ali", "GET", f"{UI}/panel"))[1]
    assert not assistants.bar_wanted(app.state, A) and app.state.desk.marks("m") == {}
    print("without assistant tokens the pages are as they were  OK")


def main() -> None:
    test_terminal()
    with App(config([])) as app:
        app.loop.run_until_complete(test_without(app))
    with App(config([token(1, "free", FREE), token(2, "shy", ASK)])) as app:
        assert len(app.state.config.assistant_tokens) == 2, app.state.config.load_notes
        app.loop.run_until_complete(scenario(app))
    print("PASS: the Assistants page and its calls")


if __name__ == "__main__":
    main()
