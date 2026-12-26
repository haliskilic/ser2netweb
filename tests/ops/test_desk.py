"""The desk (ser2netweb/desk.py): the gate every action of an assistant token passes.

On a clock of its own (Time: an event loop whose time jumps to the next timer), so every
limit is waited for whole:
  * each refusal, in the order the docstring says: paused, no such line / no right, kept off,
    the time to act over, a person at the line, another token's reservation or job, a client that
    wrote (not the poll string, not an assistant token); a token without the line can't tell it
    from one that doesn't exist;
  * an action that needs several rights: one question, one yes; 15 minutes for the kind shown;
    what became of an action, recorded by who did it;
  * a person's yes: waiting and joining (the newest call gets the answer), once is one action,
    15 minutes are this token, this line, this right; no; no answer; the bounds; what ends a
    request meanwhile: a pause, a takeover, an edit, a revocation, a stop of ser2netweb, a client
    that takes its call back;
  * everything looked at again after the wait; a cancelled call never acts, and leaves the
    request for the next one;
  * reservations: the short one, idle, the limit, a job that runs, reading, the bounds;
  * jobs: stopped with the line, the token, all of them; one noted too late; whose it is;
  * calls under way: each way they end, at once, the port let go before a person's key; a call
    that only reads; a reservation's limit in the middle of one;
  * a line that is connected to something else: whatever was for the one before ends;
  * people: typing is cheap, the takeover once; settled() waits for the port;
  * the sweep: an account gone, a token expired, a line deleted, config.json read again;
  * the settings: kept over a restart, not saved, saved while a request is cancelled, not from a
    backup;
  * an older ser2netweb drops both keys.

Run: python3 tests/ops/test_desk.py
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import selectors
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root and lib/ on sys.path)

from ser2netweb import desk as D
from ser2netweb.config import AppConfig, ConfigError, ConfigStore, User
from ser2netweb.desk import Action, Desk, NotSaved, Refused
from ser2netweb.aitokens import AssistantToken
from ser2netweb.engine.writerhold import WriterHold
from ser2netweb.signins import SignIns
from ser2netweb.state import AppState

A, B, BUS = "m-aaaa000001", "m-bbbb000001", "c-cccc000001"
SEND = Action("send", "send 7 bytes", b"reboot\n")


class Time(asyncio.SelectorEventLoop):
    """An event loop whose clock stands still while something is ready, and jumps to the next
    timer when nothing is."""

    def __init__(self) -> None:
        self.t = 1000.0
        loop = self

        class Jump(selectors.DefaultSelector):
            def select(self, timeout=None):
                events = super().select(0)
                if not events and timeout is None:
                    raise RuntimeError("the test waits for nothing")
                if not events and timeout > 0:
                    loop.t += timeout
                return events
        super().__init__(Jump())

    def time(self) -> float:
        return self.t


def token(name="rig", tid="", lines=(A,), rights=None, **more) -> AssistantToken:
    return AssistantToken(id=tid or f"id-{name}", name=name, sha256="0" * 64, lines=tuple(lines),
                       rights=rights or {"read": "free", "send": "free", "run": "free"}, **more)


class Job:
    """A console job (`who`: who started it) or, `can`, one of a bus."""

    def __init__(self, label="assistant-token:rig", line=A, kind="sequence", title="flash",
                 can=False, transmits=True) -> None:
        self.running, self.finished, self.why = True, False, ""
        self.task, self.id = None, "t1"
        self.mapping_id, self.kind, self.title = line[2:], kind, title
        self.who = SimpleNamespace(label=label, rest="token" in label)
        self.starter, self.user = (self.who if can else None), label
        self.transmits, self.configures = transmits, False

    def revoke(self, why: str) -> None:
        self.why, self.finished = why, True


class World:
    """A stand-in for AppState: what the desk uses of it, on the loop's clock."""

    def __init__(self, loop: Time, *tokens: AssistantToken) -> None:
        cfg = AppConfig.from_dict({
            "mappings": [{"id": A[2:], "name": "board-a"}, {"id": B[2:], "name": "board-b"}],
            "can_buses": [{"id": BUS[2:], "name": "car", "adapter": {"backend": "virtual"}}],
            "users": [{"username": "ali", "password_hash": "x", "role": "operator"},
                      {"username": "root", "password_hash": "x", "role": "admin"}]})
        cfg.assistant_tokens = list(tokens)
        self.loop, self.config = loop, cfg
        self.audits: list[tuple] = []
        self.inputs: dict[str, float] = {}
        self.serial: dict[str, Job] = {}
        self.can_jobs: dict[str, Job] = {}
        self.stopped: list[tuple] = []
        self.hold = None    # who has the port alone (WriterHold)
        self.lease = None   # the bus's adapter is lent out
        self.senders: list[str] = []   # whose periodic frames the bus sends
        self.supervisor = SimpleNamespace(get_runner=lambda mid: SimpleNamespace(
            inputs=self.inputs, writer_hold=self.hold) if mid == A[2:] else None)
        self.sequences = SimpleNamespace(
            get=self.serial.get, stop=self.stop, running_on=lambda mid: [
                j for j in self.serial.values() if j.mapping_id == mid and j.running])
        self.can = SimpleNamespace(
            jobs=SimpleNamespace(get=self.can_jobs.get, jobs=lambda bid: [
                j for j in self.can_jobs.values() if j.mapping_id == bid]),
            lend=SimpleNamespace(lease=lambda bid: self.lease),
            senders=lambda bid: self.senders)
        self.signins = SignIns()
        self.signins.restore({"since": {"ldap": 1}, "recorded": {"from": 1, "until": time.time()}})
        self.signins.load([])   # (on record since 1970)
        self.fail = ""
        self.lock = asyncio.Lock()   # (one change of the configuration at a time, as config_lock)
        self.saved_lines: set[str] = set()   # (in config.json, deleted live)
        self.desk = Desk(self, loop.time)

    def stop(self, job_id, who):
        self.stopped.append((job_id, who.label))
        self.serial[job_id].running = False

    def log(self, msg):
        pass

    def audit(self, ip, action, detail="", user=""):
        self.audits.append((action, detail, user))

    @contextlib.asynccontextmanager
    async def edit_config(self):
        async with self.lock:
            was = self.config.assistants_paused, dict(self.config.assistants_kept_off)
            yield
            await asyncio.sleep(0.01)
            if self.fail:
                self.config.assistants_paused, self.config.assistants_kept_off = was
                raise ConfigError(self.fail)

    def line_keys(self):
        return set(D.aitokens.line_keys(self.config)) | self.saved_lines

    async def refused(self, tok, line=A, action=SEND, **kw) -> Refused:
        try:
            await self.desk.permit(tok, line, action, **kw)
        except Refused as e:
            return e
        raise AssertionError("permitted")

    async def code(self, tok, line=A, action=SEND, **kw) -> str:
        try:
            await self.desk.permit(tok, line, action, **kw)
        except Refused as e:
            return e.code
        return "ok"


def run(test, *tokens) -> None:
    loop = Time()
    asyncio.set_event_loop(loop)
    try:
        w = World(loop, *tokens)

        async def whole():
            await test(w)
            w.desk.close()
        loop.run_until_complete(whole())
    finally:
        asyncio.set_event_loop(None)
        loop.close()


async def ticks(n=5) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------- refusals
def test_refusals() -> None:
    rig, other = token(), token("other", rights={"read": "free", "send": "free"})
    ro = token("ro", rights={"read": "free"})

    async def go(w: World) -> None:
        d = w.desk
        assert await w.code(rig) == "ok"
        assert w.audits[-1] == ("assistant_send", "board-a: send 7 bytes", "assistant-token:rig")
        # no right; a foreign line, an unknown one and no line at all sound the same
        assert (await w.refused(ro)).code == "no_right"
        assert (await w.refused(rig, action=Action("restart", "restart"))).code == "no_right"
        texts = {(e.code, e.text) for e in [await w.refused(rig, x) for x in
                                            (B, "m-nosuchline", "", "x", "c-1")]}
        assert texts == {("no_right", "This token has no such line.")}, texts
        # another token's short reservation, until SHORT_S after its last action
        e = await w.refused(other)
        assert (e.code, e.holder) == ("reserved", "assistant-token:rig") and 59 < e.retry_s <= 60, e
        await asyncio.sleep(D.SHORT_S - 1)
        assert await w.code(other) == "reserved"
        await asyncio.sleep(1.1)
        assert await w.code(other) == "ok" and await w.code(rig) == "reserved"
        assert d.release(rig, A) is False and d.release(other, A) is True
        # a client wrote; the poll string never gets into inputs; assistant tokens' own don't count
        w.inputs["client 10.0.0.5:51234"] = w.loop.time()
        e = await w.refused(rig)
        assert (e.code, e.holder) == ("in_use", "client 10.0.0.5:51234"), e
        assert 0 < e.retry_s <= D.CLIENT_S
        for i, mine in enumerate((
                "assistant assistant-token:rig", "assistant ali (assistant-token:rig)",
                "exchange (ali (assistant-token:rig))", "exchange (assistant-token:rig)",
                "sequence “boot (x)” (job 12ab34cd12ab34cd, ali (assistant-token:rig))")):
            w.inputs.clear()
            w.inputs[mine] = w.loop.time()
            assert await w.code(rig) == "ok", mine
        for theirs in ("exchange (api-token:ci)", "MQTT assistant-token:rig",
                       "command “x” (job 12ab, ali)", "command “web console ” (job 12ab, ali)"):
            w.inputs.clear()
            w.inputs[theirs] = w.loop.time()
            w.inputs["assistant assistant-token:rig"] = w.loop.time()   # (written after it)
            assert await w.code(rig) == "in_use", theirs
        await asyncio.sleep(D.CLIENT_S)
        assert await w.code(rig) == "ok"
        # a person's console is person_acted's (its terminal also answers the device by itself)
        w.inputs["web console ali (10.0.0.9)"] = w.loop.time()
        assert await w.code(rig) == "ok"
        # a person at the line
        d.person_acted(A, "ali", "typed in the console")
        e = await w.refused(rig)
        assert (e.code, e.holder) == ("taken_over", "ali") and e.retry_s == D.PERSON_S, e
        await asyncio.sleep(30)
        d.person_acted(A, "ali", "typed in the console")   # (a key: the minute begins anew)
        await asyncio.sleep(D.PERSON_S - 0.5)
        assert await w.code(rig) == "taken_over"
        await asyncio.sleep(0.6)
        assert await w.code(rig) == "ok"
        # the time to act over: before the person, after "kept off"
        w.config.assistant_tokens[0].act_until = time.time() - 1
        d.person_acted(A, "ali", "x")
        assert await w.code(rig) == "act_ended"
        await d.keep_off(A, 1, "ali")
        e = await w.refused(rig)
        assert e.code == "kept_off" and 3590 < e.retry_s <= 3600, (e, e.retry_s)
        # the token's state, before anything about the line
        w.config.assistant_tokens[0].paused = True
        assert await w.code(rig) == "paused" and await w.code(rig, "m-nosuch") == "paused"
        w.config.assistant_tokens[0].paused = False
        w.config.assistant_tokens[0].expires = time.time() - 1
        assert await w.code(rig) == "revoked"
        del w.config.assistant_tokens[0]
        assert await w.code(rig) == "revoked"
        await d.pause("root")
        assert await w.code(rig) == "paused" and await w.code(other) == "paused"
        # what was refused is seen, the same in a row once
        last = d.activity[-1]
        assert last.result == "refused:paused", last
        n = len(d.activity)
        for _ in range(3):
            await w.code(other)
        assert len(d.activity) == n and d.activity[-1].count == 4, d.activity[-1]
    run(go, rig, other, ro)

    async def owner(w: World) -> None:
        mine = w.config.assistant_tokens[0]
        assert await w.code(mine) == "ok"
        ali = w.config.get_user("ali")
        ali.role = "viewer"
        assert await w.code(mine) == "revoked"
        ali.role = "operator"
        assert await w.code(mine) == "ok"
        w.config.users.remove(ali)
        assert await w.code(mine) == "revoked"
        w.config.users.append(User(username="ali", role="operator", source="ldap"))
        assert await w.code(mine) == "revoked"   # (another account of that name)
    run(owner, token("mine", user="ali"))

    async def away(w: World) -> None:
        """An LDAP account that has not signed in for long; right after a start: not known yet."""
        w.config.get_user("ali").source, w.config.ldap.enabled = "ldap", True
        mine = w.config.assistant_tokens[0]
        e = await w.refused(mine)
        assert e.code == "revoked" and "has not signed in for 30 days" in e.text, e
        w.signins.loaded = False
        assert (await w.refused(mine)).retry_s == 5
        w.signins.note(mine.user, mine.source, time.time() - 86400)
        assert await w.code(mine) == "ok"
        w.config.assistant_tokens_enabled = False
        assert await w.code(mine) == "revoked"
    run(away, token("mine", user="ali", source="ldap"))
    print("refusals: each one, in order; a line the token doesn't have can't be told from none; "
          "clients, the poll string, assistant tokens' own writes; the token's account  OK")


# ---------------------------------------------------------------------------- approvals
def ask_token(name="rig", **more) -> AssistantToken:
    return token(name, rights={"read": "free", "send": "ask", "run": "ask",
                                "control": "ask"}, **more)


def test_approvals() -> None:
    async def go(w: World) -> None:
        d = w.desk
        rig = w.config.assistant_tokens[0]
        # not waiting at all, then joined; the time left is told
        e = await w.refused(rig)
        assert e.code == "waiting" and e.approval and 119 < e.left_s <= 120, (e, e.left_s)
        [ask] = d.waiting()
        assert (ask.id, ask.action, ask.line_name, ask.name) == \
            (e.approval, SEND, "board-a", "rig"), ask
        assert d.reservation(A) is None and not w.audits   # (nothing is done yet)
        # a call waits its time, then says so; the same call again waits on
        start = w.loop.time()
        e = await w.refused(rig, wait_s=50)
        assert e.code == "waiting" and w.loop.time() - start == 50 and e.approval == ask.id
        call = asyncio.ensure_future(d.permit(rig, A, SEND, wait_s=50, ip="10.0.0.9"))
        await asyncio.sleep(10)
        assert d.answer(ask.id, "once", "ali", "10.0.0.1") == ""
        await call
        assert [a[0] for a in w.audits] == ["assistant_approve", "assistant_send"], w.audits
        assert w.audits[0][1:] == ("board-a: send 7 bytes, asked by assistant-token:rig", "ali")
        assert d.answer(ask.id, "once", "ali") == "answered"
        # once was once: the same action asks anew
        e = await w.refused(rig)
        assert e.code == "waiting" and e.approval != ask.id
        # approved while no call waits: the next one takes it, one only
        assert d.answer(e.approval, "once", "ali") == ""
        assert d.answer(e.approval, "no", "root") == "answered"
        assert await w.code(rig) == "ok" and await w.code(rig) == "waiting"
        # ... but not later than APPROVED_S
        [ask] = d.waiting()
        d.answer(ask.id, "once", "ali")
        await asyncio.sleep(D.APPROVED_S + 0.1)
        assert await w.code(rig) == "waiting" and d.waiting()[0].id != ask.id
        # no: the waiting call and the same action again, for a while; another one may ask
        [ask] = d.waiting()
        call = asyncio.ensure_future(w.refused(rig, wait_s=50))
        await ticks()
        assert d.answer(ask.id, "no", "ali") == ""
        assert (await call).code == "denied" and await w.code(rig) == "denied"
        assert w.audits[-1][0] == "assistant_deny"
        await asyncio.sleep(D.DENIED_S + 0.1)
        assert await w.code(rig, action=Action("send", "send 7 bytes", b"REBOOT\n")) == "waiting"
        assert await w.code(rig) == "waiting"
        # nobody answers: no
        start = w.loop.time()
        e = await w.refused(rig, wait_s=60)
        e = await w.refused(rig, wait_s=60) if e.code == "waiting" else e
        e = await w.refused(rig, wait_s=60) if e.code == "waiting" else e
        assert e.code == "denied" and "Nobody answered" in e.text, e
        assert 119 < w.loop.time() - start <= 120.1, w.loop.time() - start
        await asyncio.sleep(D.SWEEP_S * 2)
        assert not d.waiting()
    run(go, ask_token())

    async def joined(w: World) -> None:
        """Three identical calls at once: one request, one action, by the newest call."""
        d, rig = w.desk, w.config.assistant_tokens[0]
        calls = []
        for _ in range(3):
            calls.append(asyncio.ensure_future(w.code(rig, wait_s=50)))
            await ticks()
        [ask] = d.waiting()
        assert [c.done() for c in calls] == [True, True, False]
        assert [c.result() for c in calls[:2]] == ["waiting", "waiting"]
        d.answer(ask.id, "once", "ali")
        assert await calls[2] == "ok"
        assert sum(a[0] == "assistant_send" for a in w.audits) == 1
        # superseded in the very moment of the answer: still once
        first = asyncio.ensure_future(w.code(rig, wait_s=50))
        await ticks()
        [ask] = d.waiting()
        second = asyncio.ensure_future(w.code(rig, wait_s=50))
        await ticks(1)
        d.answer(ask.id, "once", "ali")
        got = sorted([await first, await second])
        assert got == ["ok", "waiting"] and not d.waiting(), got
        # the answer first, then the same call before the waiting one runs: once
        await asyncio.sleep(1)
        first = asyncio.ensure_future(w.code(rig, wait_s=50))
        await ticks()
        [ask] = d.waiting()
        d.answer(ask.id, "once", "ali")
        got = [await w.code(rig), await first]
        assert got == ["ok", "waiting"] and not d.waiting(), got
        # a cancelled call (its client hung up) does nothing, also when the answer came just
        # before; the request is there for the next call
        for answered in (False, True):
            call = asyncio.ensure_future(w.code(rig, wait_s=50))
            await ticks()
            [ask] = d.waiting()
            n = len(w.audits)
            if answered:
                d.answer(ask.id, "once", "ali")
            call.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await call
            assert call.cancelled() and not any(a[0] == "assistant_send" for a in w.audits[n:])
            if not answered:
                d.answer(ask.id, "once", "ali")
            assert await w.code(rig) == "ok"
    run(joined, ask_token())

    async def quarter(w: World) -> None:
        """15 minutes: this token, this line, this right; what waits for the same goes on."""
        d = w.desk
        rig, other = w.config.assistant_tokens
        two = Action("send", "send 1 byte", b"\n")
        calls = [asyncio.ensure_future(w.code(rig, action=x, wait_s=50)) for x in (SEND, two)]
        reset = asyncio.ensure_future(w.code(rig, action=Action("control", "reset"), wait_s=50))
        await ticks()
        assert len(d.waiting()) == 3
        d.answer(next(a.id for a in d.waiting() if a.action is SEND), "15min", "ali")
        assert [await c for c in calls] == ["ok", "ok"]
        assert "for 15 min" in w.audits[0][1], w.audits[0]
        await ticks()
        assert not reset.done() and [a.action.right for a in d.waiting()] == ["control"]
        assert await w.code(rig, action=Action("send", "send 3 bytes", b"abc")) == "ok"
        assert await w.code(rig, B) == "waiting", "another line"
        d.release(rig, A)
        assert await w.code(other) == "waiting", "another token"
        await asyncio.sleep(D.GRANT_S - 61)
        assert (await reset) in ("waiting", "denied")
        assert await w.code(rig) == "ok"
        await asyncio.sleep(61.1)
        assert await w.code(rig) == "waiting"
        # a person who steps in ends it early
        d.answer(d.waiting()[-1].id, "15min", "ali")
        assert await w.code(rig) == "ok"
        d.person_acted(A, "ali", "typed in the console")
        await asyncio.sleep(D.PERSON_S + 0.1)
        assert await w.code(rig) == "waiting"
    run(quarter, ask_token(lines=(A, B)), ask_token("other"))

    async def more_rights(w: World) -> None:
        """An action that needs more than one right: one question, and a yes is one to all of it;
        15 minutes are only the kind it was shown as."""
        d = w.desk
        rig, resets, looks = w.config.assistant_tokens
        both = Action("control", "reset, then send 1 byte", b" ", also=("send",))
        assert both.digest() != Action("control", "reset, then send 1 byte", b" ").digest()
        assert (await w.refused(looks, action=both)).code == "no_right"
        assert await w.code(rig, action=both) == "waiting"
        [ask] = d.waiting()
        assert ask.right == "control" and d.answer(ask.id, "once", "ali") == ""
        n = len(w.audits)
        assert await w.code(rig, action=both) == "ok" and not d.waiting()
        assert [a[0] for a in w.audits[n:]] == ["assistant_control", "assistant_send"], w.audits[n:]
        assert await w.code(rig, action=both) == "waiting"
        d.answer(d.waiting()[0].id, "15min", "ali")
        assert await w.code(rig, action=both) == "ok", "the one that was answered"
        assert await w.code(rig, action=Action("control", "reset")) == "ok"
        assert await w.code(rig) == "waiting", "nobody allowed typing"
        d.answer(d.waiting()[0].id, "no", "ali")
        await asyncio.sleep(D.NO_S + 0.1)
        assert await w.code(rig, action=both) == "waiting", "15 minutes for resets, not for typing"
        [ask] = d.waiting()
        assert ask.right == "send" and d.answer(ask.id, "15min", "ali") == ""
        assert await w.code(rig, action=both) == "ok" and await w.code(rig, action=both) == "ok"
        d.release(rig, A)
        # only the right that asks is asked for; an answer to another question covers its part
        assert await w.code(resets, action=both) == "waiting"
        assert [a.right for a in d.waiting()] == ["send"]
    async def stale(w: World) -> None:
        """The kind a request is for changes when another answer covers a part of it: 15 minutes
        are only for the kind that was on the screen."""
        d = w.desk
        rig = w.config.assistant_tokens[0]
        both = Action("control", "reset, then send 1 byte", b" ", also=("send",))
        assert await w.code(rig, action=both) == "waiting"
        assert await w.code(rig, action=Action("control", "reset")) == "waiting"
        one, two = sorted(d.waiting(), key=lambda a: len(a.action.rights))
        assert d.answer(one.id, "15min", "ali", right="control") == ""
        assert (two.right, two.state) == ("send", D.WAITING), two
        assert d.answer(two.id, "15min", "eve", right="control") == "changed"
        assert two.state == D.WAITING and await w.code(rig) == "waiting", "nothing was allowed"
        assert d.answer(two.id, "once", "eve", right="control") == ""
        assert await w.code(rig, action=both) == "ok" and await w.code(rig) == "waiting"
    run(stale, ask_token())

    run(more_rights, ask_token(),
        token("other", rights={"read": "free", "control": "free", "send": "ask"}),
        token("looks", rights={"read": "free", "control": "ask"}))

    async def bounds(w: World) -> None:
        d = w.desk
        rig = w.config.assistant_tokens[0]
        for i in range(D.ASKS_PER_TOKEN):
            assert await w.code(rig, action=Action("send", "x", b"%d" % i)) == "waiting"
        e = await w.refused(rig)
        assert e.code == "limit" and 119 < e.retry_s <= 120, e
        big = Action("send", "x", b"a" * (D.ASK_DATA_MAX + 1))
        assert await w.code(w.config.assistant_tokens[1], action=big) == "too_long"
        assert await w.code(w.config.assistant_tokens[1], action=Action(
            "send", "x", detail="a" * (D.DETAIL_MAX + 1))) == "too_long"
        for t in w.config.assistant_tokens[1:]:
            for i in range(D.ASKS_PER_TOKEN):
                await w.code(t, action=Action("send", "x", b"%d" % i))
        assert len(d.waiting()) == D.ASKS_MAX, len(d.waiting())
        # what it is about is the exact action: every part counts, and where a part ends
        some = [Action("send", "a", b"b"), Action("run", "a", b"b"), Action("send", "ab"),
                Action("send", "a", b"", "b"), Action("send", "a", b"c"), Action("send", "a")]
        assert len({a.digest() for a in some}) == len(some)
    run(bounds, *(ask_token(f"t{i}") for i in range(12)))
    print("approvals: waiting, joined, once is one action whoever calls, 15 minutes are this "
          "token, line and right; no, no answer, too late, the bounds; a call that is gone "
          "does nothing  OK")


def test_answered() -> None:
    """What is remembered of a question that waits no more: who answered it and what became of it;
    where it stood on the page; a person's no is one to asking too."""
    async def go(w: World) -> None:
        d, rig = w.desk, w.config.assistant_tokens[0]
        two = Action("send", "send 1 byte", b"x")

        async def asks(action=SEND):
            call = asyncio.ensure_future(d.permit(rig, A, action, wait_s=50, record=False))
            await ticks()
            return call, next(a for a in d.waiting() if a.action is action)

        # yes, and what went out: whoever is late hears both
        call, first = await asks()
        _other, second = await asks(two)
        assert d.answered(first.id) is None and d.answer(first.id, "once", "ali") == ""
        await call
        got = d.answered(first.id)
        assert (got.answer, got.by, got.went, got.state) == ("once", "ali", None, D.USED), got
        assert abs(got.at - time.time()) < 5
        d.done(rig, A, SEND, went=True)
        assert d.answer(first.id, "no", "eve") == "answered" and d.answered(first.id).went is True
        assert d.answered(first.id).by == "ali", "the first one's answer stands"
        # it stays where it stood, the new ones below it
        assert [a.id for a in d.questions()] == [first.id, second.id]
        await asyncio.sleep(1)
        _third, third = await asks(Action("control", "reset"))
        assert [a.id for a in d.questions()] == [first.id, second.id, third.id]
        assert d.answer(second.id, "no", "ali") == ""
        await asyncio.sleep(D.SHOWN_S - 2)
        assert [a.id for a in d.questions()] == [first.id, second.id, third.id]
        await asyncio.sleep(2.1)
        assert [a.id for a in d.questions()] == [first.id, third.id], "shown longer: eve was late"
        await asyncio.sleep(D.LATE_S)
        assert [a.id for a in d.questions()] == [third.id]
        # nothing went: said too; 15 minutes; a yes nobody took
        d.withdraw(rig.id, A, third.action)
        assert d.answer(third.id, "once", "ali") == "gone" and d.answered(third.id) is None
        assert d.questions()[-1].state == D.WITHDRAWN
        call, ask = await asks()
        d.answer(ask.id, "15min", "ali")
        await call
        d.done(rig, A, SEND, "nothing went out", went=False)
        assert (d.answered(ask.id).answer, d.answered(ask.id).went) == ("15min", False)
        d.token_changed(rig.id)
        call, ask = await asks(two)
        call.cancel()
        d.answer(ask.id, "once", "ali")
        await asyncio.sleep(D.APPROVED_S + D.SWEEP_S + 0.1)
        assert d.answered(ask.id).went is False
        # taken over in between: the yes counted, and is told
        call, ask = await asks(two)
        call.cancel()
        d.answer(ask.id, "once", "ali")
        d.person_acted(A, "eve", "typed")
        assert (ask.state, ask.by, ask.answer, ask.went) == (D.WITHDRAWN, "ali", "once", False), ask
        # not for ever, and not without a bound
        await asyncio.sleep(D.OVER_S + 1)
        assert d.answered(first.id) is None and d.answer(first.id, "no", "eve") == "gone"
        for i in range(D.OVER_KEPT + 5):
            act = Action("send", "x", b"%d" % i)
            call, ask = await asks(act)
            if i == 0:
                d.answer(ask.id, "once", "ali")
                kept = ask.id
            else:
                d.withdraw(rig.id, A, act)
            with contextlib.suppress(Refused):
                await call
        assert len(d._over) == D.OVER_KEPT and d.answered(kept), "what was answered stays longest"
        assert len(d.questions()) <= D.SHOWN_MAX
    run(go, ask_token())

    async def noes(w: World) -> None:
        d = w.desk
        rig, other = w.config.assistant_tokens

        async def no(i, answer="no"):
            assert await w.code(rig, action=Action("send", f"send {i}")) == "waiting", i
            assert d.answer(d.waiting()[-1].id, answer, "ali") == ""

        def left(e):
            assert e.code == "limit" and "said no" in e.text and "person you work for" in e.text, e
            return round(e.retry_s)
        await no(1)
        assert left(await w.refused(rig, action=Action("send", "another way"))) == D.NO_S
        assert await w.code(rig, B) == "waiting" and await w.code(other) == "waiting"
        d.withdraw(rig.id, B, SEND)
        await asyncio.sleep(D.NO_S + 0.1)
        await no(2)
        await asyncio.sleep(D.NO_S + 0.1)
        await no(3)
        e = await w.refused(rig, action=Action("control", "reset"))
        assert left(e) == D.NOS_S and "3 times" in e.text, e
        await asyncio.sleep(D.NO_S + 0.1)
        assert left(await w.refused(rig, action=Action("send", "send 3"))) < D.NOS_S
        await asyncio.sleep(D.NOS_S - D.NO_S)
        # a yes in between: counted from the start
        await no(4, "once")
        await no(5)
        assert left(await w.refused(rig)) == D.NO_S
        # a person changed the token: asked anew
        d.token_changed(rig.id)
        assert await w.code(rig) == "waiting"
        # one of an hour ago counts no more; the memory of them has a bound
        d._noes.clear()
        d.withdraw(rig.id, A, SEND)
        await no(6)
        await asyncio.sleep(D.NO_S + 0.1)
        await no(7)
        await asyncio.sleep(D.NOES_S + 0.1)
        await no(8)
        assert left(await w.refused(rig)) == D.NO_S and d.ask_pauses()[0].noes == 1
        gone = d._over[next(reversed(d._over))]
        for i in range(D.NOS_KEPT + 10):
            d._count_no(dataclasses.replace(gone, token_id=f"t{i}"), True)
        assert len(d._noes) == D.NOS_KEPT and (rig.id, A) not in d._noes
        assert (f"t{D.NOS_KEPT + 9}", A) in d._noes and not d.ask_pauses(), "no such tokens"
        await asyncio.sleep(D.NOES_S)
        d._count_no(gone, True)
        assert list(d._noes) == [(rig.id, A)], "the old ones went"
    run(noes, ask_token(lines=(A, B)), ask_token("other"))

    async def together(w: World) -> None:
        """Noes to questions that waited together are one; a person sees how long a token may not
        ask, and lets it ask again: all of them on the line, or one."""
        d = w.desk
        rig, other = w.config.assistant_tokens

        async def three(first):
            for i in range(3):
                assert await w.code(rig, action=Action("send", f"send {first + i}")) == "waiting"
            for a in d.waiting():
                assert d.answer(a.id, "no", "ali") == ""
        await three(0)
        (p,) = d.ask_pauses()
        assert (p.token_id, p.name, p.line, p.line_name, p.noes) == (
            rig.id, "rig", A, d.line_name(A), 1), p
        assert abs(p.again - time.time() - D.NO_S) < 5
        await asyncio.sleep(D.NO_S + 0.1)
        assert not d.ask_pauses() and d.ask_again(A, "ali") is False
        await three(3)
        assert d.ask_pauses(A)[0].noes == 2 and not d.ask_pauses(B)
        await asyncio.sleep(D.NO_S + 0.1)
        # one that is asked while one of these still waits is another question
        assert await w.code(rig, action=Action("send", "send 6")) == "waiting"
        assert await w.code(rig, action=Action("send", "send 7")) == "waiting"
        d.answer(d.waiting()[0].id, "no", "ali")
        d._noes[(rig.id, A)] = dataclasses.replace(d._noes[(rig.id, A)], n=1, until=0.0)
        assert await w.code(rig, action=Action("send", "send 8")) == "waiting"
        for a in d.waiting():
            d.answer(a.id, "no", "ali")
        assert d.ask_pauses()[0].noes == 2, d.ask_pauses()
        # "Ask again now": also for the very same action
        assert await w.code(other) == "waiting"
        d.answer(d.waiting()[0].id, "no", "ali")
        assert [p.name for p in d.ask_pauses()] == ["other", "rig"] or len(d.ask_pauses()) == 2
        assert d.ask_again(A, "eve", "10.0.0.9", token_id=rig.id) is True
        assert [p.name for p in d.ask_pauses()] == ["other"]
        assert await w.code(rig, action=Action("send", "send 8")) == "waiting"
        assert (await w.refused(other)).code == "denied"
        assert w.audits[-1] == ("assistant_ask_again", "board-a: rig", "eve"), w.audits[-3:]
        assert "ask_again" in [a.result for a in d.activity] and \
            next(a for a in d.activity if a.result == "ask_again").by == "eve"
        assert d.ask_again(A, "eve") is True and not d._noes
        assert await w.code(other) == "waiting" and d.ask_again(A, "eve") is False
        # "Let assistants on again" lifts it too, also where they were not kept off
        for off in (True, False):
            d.answer(d.waiting()[0].id, "no", "ali")
            assert d.ask_pauses()
            if off:
                await d.keep_off(A, 1, "ali")
            assert await d.let_on(A, "ali") is True and not d.ask_pauses(), off
            assert await d.let_on(A, "ali") is False
            assert await w.code(other) == "waiting", off
    run(together, ask_token(), ask_token("other"))

    async def fates(w: World) -> None:
        """What became of it, from the call that took the yes, and no other."""
        d, rig = w.desk, w.config.assistant_tokens[0]
        status = {"state": "running"}
        w.desk.state.supervisor.status = lambda _id: dict(status)

        async def allowed(action, answer="once"):
            call = asyncio.ensure_future(d.permit(rig, A, action, wait_s=50, record=False))
            await ticks()
            ask = d.waiting()[-1]
            assert d.answer(ask.id, answer, "ali") == ""
            await call
            return ask
        part = D.Fate(1344, 4001, "byte")
        ask = await allowed(SEND, "15min")
        d.cut(rig, A, SEND)
        assert ask.fate is None and ask.went is None, "nothing went out yet"
        d.done(rig, A, SEND, "1344 of 4001 bytes went out", fate=part)
        d.cut(rig, A, SEND)
        assert (ask.went, ask.fate, ask.outcome) == (True, part, "1344 of 4001 bytes went out")
        # the same again, by the 15 minutes: another call, another outcome
        again = dataclasses.replace(SEND)
        await d.permit(rig, A, again, record=False)
        d.done(rig, A, again, "nothing went out", went=False)
        d.done(rig, A, dataclasses.replace(SEND), "all of it")
        assert (ask.went, ask.fate, ask.outcome) == (True, part, "1344 of 4001 bytes went out")
        # in two parts: the first went out, the second was cut off
        two = Action("control", "reset, then send 1 byte", b" ", also=("send",))
        ask = await allowed(two)
        d.done(rig, A, two, "a reset went out", right="control")
        assert (ask.went, ask.fate) == (True, None)
        d.cut(rig, A, two)
        d.done(rig, A, two, "nothing more", went=False, right="send")
        assert ask.went is True and ask.fate == D.Fate(cut=True)
        # a restart: whether it runs again shows only later
        restart = Action("restart", "restart it")
        for state, soon, later in (
                ({"state": "running"}, "", ""),
                ({"state": "error", "last_error": "port taken\n"}, "port taken", "port taken"),
                ({"state": "device-missing", "link_error": "no such file"}, "", "no such file"),
                ({"state": "stopped"}, "", "stopped"), ({}, "", "")):
            d.token_changed(rig.id)
            status.clear()
            status.update(state)
            ask = await allowed(restart)
            d.done(rig, A, restart, "restarted")
            assert d.answered(ask.id).down == soon, (state, ask.down)
            await asyncio.sleep(D.UP_S + D.SWEEP_S + 0.1)   # (nobody looks: the desk does)
            assert ask.down == later, (state, ask.down)
            d.questions()
            await asyncio.sleep(D.UP_LOOK_S)
            status["state"] = "error"   # (another reason, much later)
            assert d.answered(ask.id).down == later, (state, ask.down)
    run(fates, token(rights={"read": "free", **dict.fromkeys(
        ("send", "control", "restart"), "ask")}))

    async def nobody(w: World) -> None:
        """Without an answer: written down as that, whoever notices it first; and the line has
        the name it has now."""
        d, rig = w.desk, w.config.assistant_tokens[0]
        for wait in (True, False):
            d.activity.clear()
            w.audits.clear()
            call = asyncio.ensure_future(w.refused(rig, wait_s=50))
            await ticks()
            w.config.get_mapping(A[2:]).name = "renamed"
            for _ in range(2):
                assert (await call).code == "waiting"
                call = asyncio.ensure_future(w.refused(rig, wait_s=50))
            if wait:
                assert (await call).code == "denied"
            else:
                call.cancel()
                await asyncio.sleep(D.ANSWER_S)
            await asyncio.sleep(D.SWEEP_S * 2)
            assert [a.result for a in d.activity] == ["asked", "expired"], list(d.activity)
            [(action, detail, user)] = w.audits
            assert (action, user) == ("assistant_unanswered", rig.audit_label) and \
                detail.startswith("renamed: send 7 bytes: nobody answered within"), detail
            await asyncio.sleep(D.DENIED_S)
        await w.code(rig)
        d.answer(d.waiting()[0].id, "no", "ali")
        assert w.audits[-1][1].startswith("renamed: send 7 bytes")
    run(nobody, ask_token())

    async def last(w: World) -> None:
        """Refusals push nothing out that was done."""
        d, rig, ro = w.desk, *w.config.assistant_tokens
        for i in range(3):
            await w.code(rig, action=Action("send", f"send {i}"))
        for i in range(D.ACTIVITY_KEPT * 2):
            await w.code(ro, action=Action("send", f"try {i}"))
        d.person_acted(A, "ali", "typed")
        assert len(d.activity) == D.NOT_DONE_KEPT + 4
        assert [a.what for a in d.activity if a.result == "done"] == ["send 0", "send 1", "send 2"]
        assert [a.result for a in d.activity][-2:] == ["refused:no_right", "taken_over"]
        assert next(reversed(d.activity)) is d.activity[-1]
    run(last, token(), token("ro", rights={"read": "free"}))
    print("answered questions: who, when, what became of it; they stay where they stood; a no is "
          "one to asking too; nobody answered; what was done isn't pushed out  OK")


def test_somebodys_job() -> None:
    """A person's job runs on the line, however long it only waits: nothing goes in between."""
    async def go(w: World) -> None:
        d, rig = w.desk, w.config.assistant_tokens[0]
        restart = Action("restart", "restart the mapping")

        async def busy(line, *said, action=SEND, free=False):
            for act in (action, restart):
                if free and act is not restart:
                    assert await w.code(rig, line, act) == "ok"
                    continue
                e = await w.refused(rig, line, act)
                assert (e.code, e.retry_s) == ("in_use", 0), e
                assert all(x in e.text for x in said), e.text
                looked = d.in_use(line, act.right)
                assert looked is not None and looked.text == e.text
        for label, name in (("ali", "ali"), ("api-token:ci", "api-token:ci"),
                            ("(no login)", "a person"), ("Eve (assistant-token:x)", "Eve")):
            w.serial["j"] = job = Job(label)
            job.who.rest = label.startswith("api")
            await busy(A, "The sequence “flash” runs on this line", f"(started by {name}")
            assert await w.code(rig, B) == "ok"
        for kind in ("repeat", "command", "transfer", "program", "new"):
            w.serial["j"] = job = Job("ali", kind=kind, title="fw\u202e.bin")
            await busy(A, "“fw.bin”")
        # an assistant token's own (another one's is `reserved`)
        w.serial["j"] = Job("ali (assistant-token:rig)")
        w.serial["j"].who.rest = True
        assert await w.code(rig) == "ok"
        w.serial.clear()
        w.hold = WriterHold("exchange (api-token:ci)")
        await busy(A, "Another client has the port now", "api-token:ci")
        w.hold = WriterHold("exchange (ali (assistant-token:rig))")
        assert await w.code(rig) == "ok"
        w.hold = None
        # a CAN bus: what sends; what only listens would end with a restart
        w.can_jobs["j"] = job = Job("ali", BUS, "replay", can=True)
        await busy(BUS, "A job runs on this CAN bus: replay t1 (started by ali)")
        job.transmits = False
        await busy(BUS, "replay t1", free=True)
        job.starter = None
        await busy(BUS, "(started by ali)", free=True)
        job.finished = True
        assert await w.code(rig, BUS, restart) == "ok"
        w.lease = SimpleNamespace(user="ali")
        await busy(BUS, "lent out (started by ali)")
        w.lease = None
        w.senders = ["ali"]
        await busy(BUS, "Frames are sent again and again", free=True)
        w.senders = []
        assert d.in_use(BUS, "restart") is None and d.in_use(A) is None
    run(go, token(lines=(A, B, BUS), rights={"read": "free", "send": "free", "restart": "free"}))
    print("somebody's job on the line: named with who started it; a restart also spares what only "
          "listens  OK")


def test_ends_while_waiting() -> None:
    """What ends a request while its call waits, and what is looked at again after a yes."""
    ends = {
        "pause": (lambda w: w.desk.pause("root"), "paused"),
        "takeover": (lambda w: w.desk.person_acted(A, "ali", "typed"), "taken_over"),
        "keep off": (lambda w: w.desk.keep_off(A, 0, "ali"), "kept_off"),
        "revoke": (lambda w: (w.config.assistant_tokens.clear(),
                              w.desk.token_changed("id-rig"))[1], "revoked"),
        "token paused": (lambda w: (setattr(w.config.assistant_tokens[0], "paused", True),
                                    w.desk.token_changed("id-rig"))[1], "paused"),
        "edit": (lambda w: w.desk.token_changed("id-rig"), "revoked"),
        "right gone": (lambda w: (setattr(w.config.assistant_tokens[0], "rights", {}),
                                  w.desk.token_changed("id-rig"))[1], "no_right"),
        "close": (lambda w: w.desk.close(), "paused"),
    }
    for name, (end, code) in ends.items():
        for order in ("alone", "yes first", "yes after"):
            async def go(w: World, end=end, code=code, order=order, name=name) -> None:
                call = asyncio.ensure_future(w.code(w.config.assistant_tokens[0], wait_s=50))
                await ticks()
                [ask] = w.desk.waiting()
                # (yes first: both before the waiting call runs again; a task made before the
                # answer runs after it and before that call)
                later = name in ("pause", "keep off")
                done = asyncio.ensure_future(end(w)) if later else None
                if order == "yes first":
                    assert w.desk.answer(ask.id, "once", "ali") == ""
                if later:
                    await ticks(1)
                else:
                    end(w)
                if order == "yes after":
                    assert w.desk.answer(ask.id, "once", "ali") == "gone", name
                start = w.loop.time()
                got = await call
                assert got == code, (name, order, got)
                assert w.loop.time() - start < 0.1, (name, order, "at once")
                assert not any(a[0] == "assistant_send" for a in w.audits), (name, order)
                if done is not None:
                    await done
            run(go, ask_token())

    async def again(w: World) -> None:
        """After the yes: what nobody told the desk is seen too; the yes stays good."""
        d, (rig, other) = w.desk, w.config.assistant_tokens
        call = asyncio.ensure_future(w.code(rig, wait_s=50))
        await ticks()
        w.inputs["client 1.2.3.4:5"] = w.loop.time()
        d.answer(d.waiting()[0].id, "once", "ali")
        assert await call == "in_use"
        await asyncio.sleep(D.CLIENT_S)
        assert await w.code(rig) == "ok", "the yes was not used up"
        d.release(rig, A)
        call = asyncio.ensure_future(w.code(rig, wait_s=50))
        await ticks()
        assert await w.code(other) == "ok"   # (free: it has the line now)
        d.answer(d.waiting()[0].id, "once", "ali")
        assert await call == "reserved"
        call = asyncio.ensure_future(w.code(rig, B, wait_s=50))
        await ticks()
        w.config.assistant_tokens.remove(rig)   # (config.json read again: nobody told the desk)
        d.answer(d.waiting()[0].id, "once", "ali")
        assert await call == "revoked"
    run(again, ask_token(lines=(A, B)), token("other"))

    async def taken_back(w: World) -> None:
        """The client takes the call back: nobody can answer any more, a yes that was not used
        is gone, a no stays; another action's request is not touched."""
        d, [rig] = w.desk, w.config.assistant_tokens
        other = Action("send", "send 1 byte", b"x")
        call = asyncio.ensure_future(w.code(rig, wait_s=50))
        second = asyncio.ensure_future(w.code(rig, action=other, wait_s=50))
        await ticks()
        ask, kept = d.waiting()
        d.withdraw(rig.id, B, SEND)
        d.withdraw("id-other", A, SEND)
        assert d.waiting() == [ask, kept]
        d.withdraw(rig.id, A, SEND)
        assert d.waiting() == [kept] and d.answer(ask.id, "once", "ali") == "gone"
        assert d.activity[-1].result == "not_done", d.activity[-1]
        assert await call == "revoked" and not second.done()
        assert await w.code(rig) == "waiting"
        d.answer(d.waiting()[-1].id, "once", "ali")
        d.withdraw(rig.id, A, SEND)
        assert await w.code(rig) == "waiting", "the yes was for the call that is gone"
        d.answer(d.waiting()[-1].id, "no", "ali")
        d.withdraw(rig.id, A, SEND)
        assert await w.code(rig) == "denied"
        d.answer(kept.id, "once", "ali")
        assert await second == "ok"
        w.inputs["client 1.2.3.4:5"] = w.loop.time()
        assert d.in_use(A).code == "in_use" and d.in_use(B) is None and d.in_use(BUS) is None
        await asyncio.sleep(D.CLIENT_S)
        assert d.in_use(A) is None
    run(taken_back, ask_token())
    print("waiting for a person: a pause, a takeover, keep off, an edit, a revocation or a stop "
          "ends it at once, whichever comes first; after a yes everything is looked at again  OK")


# ---------------------------------------------------------------------------- reservations, jobs
def test_reservations() -> None:
    async def go(w: World) -> None:
        d, (rig, other) = w.desk, w.config.assistant_tokens
        r = d.reserve(rig, A, "flash‮ and\n test" + "x" * 300, 0)
        assert r.reason.startswith("flash and test") and len(r.reason) <= 200, r.reason
        assert (r.label, r.name, r.line, r.short) == ("assistant-token:rig", "rig", A, False)
        assert abs(r.until - r.since - 7200) < 1 and r.idle_s == 600
        assert d.line_view(A)["reserved"] == r
        try:
            d.reserve(other, A, "", 5)
            raise AssertionError("two reservations")
        except Refused as e:
            assert (e.code, e.holder) == ("reserved", "assistant-token:rig") and e.retry_s == 600
        # renewed by every call, also a reading one; then idle
        for _ in range(3):
            await asyncio.sleep(400)
            assert await w.code(rig) == "ok"
            await asyncio.sleep(400)
            d.touch(rig, A)
            d.touch(other, A)
        await asyncio.sleep(599)
        assert await w.code(other) == "reserved"
        await asyncio.sleep(2)
        assert d.reservation(A) is None and await w.code(other) == "ok"
        d.release(other, A)
        # its limit, whatever is done; the longest; changed by its token
        d.reserve(rig, A, "a", 20)
        d.reserve(rig, A, "b", 30)
        for _ in range(4):
            await asyncio.sleep(420)
            assert await w.code(rig) == "ok"
        assert d.reservation(A).reason == "b" and not d.reservation(A).short
        await asyncio.sleep(121)
        assert await w.code(rig) == "ok" and d.reservation(A).short   # (a short one by itself)
        far = d.reserve(rig, A, "", 1e9)
        assert abs(far.until - time.time() - 86400) < 5
        for odd in (float("nan"), -1, float("inf")):
            assert abs(d.reserve(rig, A, "", odd).until - time.time() - 7200) < 5, odd
        # a job that runs keeps a short one, and an idle one; not past its limit
        d.release(rig, A)
        assert await w.code(rig, action=Action("run", "run x")) == "ok"
        w.serial["j1"] = Job()
        d.note_job(rig.id, A, "j1", "serial")
        await asyncio.sleep(300)
        assert (await w.refused(other)).code == "reserved" and d.reservation(A)
        assert d.release(rig, A) and (await w.refused(other)).holder == "assistant-token:rig"
        d.reserve(rig, A, "", 20)
        await asyncio.sleep(1190)
        assert d.reservation(A) is not None
        await asyncio.sleep(20)
        assert d.reservation(A) is None and await w.code(other) == "reserved"   # (it runs)
        w.serial["j1"].running = False
        assert await w.code(other) == "ok"
        # an action of which nothing went out doesn't keep the line; one before it does
        act = Action("send", "send 1 byte", b"x")
        d.release(other, A)
        await d.permit(rig, A, act, record=False)
        assert d.still_mine(rig.id, A) and await w.code(other) == "reserved"
        d.done(rig, A, act, "nothing went out", went=False)
        assert d.reservation(A) is None and d.activity[-1].result == "not_done"
        assert await w.code(rig) == "ok"
        await asyncio.sleep(20)
        await d.permit(rig, A, act, record=False)
        d.done(rig, A, act, went=False)
        await asyncio.sleep(D.SHORT_S - 21)
        assert await w.code(other) == "reserved", "the first one's minute"
        await asyncio.sleep(2)
        assert await w.code(other) == "ok", "not the second one's"
        d.release(other, A)
        await d.permit(rig, A, act, record=False)   # (a job, a reservation asked for: they stay)
        w.serial["j2"] = Job()
        d.note_job(rig.id, A, "j2", "serial")
        d.done(rig, A, act, went=False)
        assert await w.code(other) == "reserved"
        w.serial["j2"].running = False
        d.release(rig, A)
        d.reserve(rig, A, "", 5)
        await d.permit(rig, A, act, record=False)
        d.done(rig, A, act, went=False)
        assert d.reservation(A) is not None and d.release(rig, A)
        # the bounds; one that reads only can't reserve
        d.release(other, A)
        for i in range(D.RESERVED_PER_TOKEN):
            w.config.mappings.append(AppConfig.from_dict(
                {"mappings": [{"id": f"x{i}", "name": f"x{i}"}]}).mappings[0])
            d.reserve(rig, f"m-x{i}", "", 5)
        for tok, line, code in ((rig, A, "limit"), (w.config.assistant_tokens[1], B, "no_right")):
            try:
                d.reserve(tok, line, "", 5)
                raise AssertionError(line)
            except Refused as e:
                assert e.code == code, e
    run(go, token(lines=("*",)), token("other"))
    print("reservations: the short one, renewed, idle, its limit, a running job, the bounds  OK")


def test_jobs() -> None:
    async def go(w: World) -> None:
        d, (rig, other) = w.desk, w.config.assistant_tokens

        async def start(jid, line=A, tok=rig, kind="serial"):
            assert await w.code(tok, line, Action("run", "run x")) == "ok"
            jobs = w.serial if kind == "serial" else w.can_jobs
            jobs[jid] = Job()
            d.note_job(tok.id, line, jid, kind)
            return jobs[jid]
        await start("s1")
        can = await start("c1", BUS, kind="can")
        assert d.owns_job(rig.id, "s1", "serial") and not d.owns_job(other.id, "s1", "serial")
        assert not d.owns_job(rig.id, "s1", "can") and d.may_go_on(rig.id)
        # a person at one line: that line's only
        d.person_acted(A, "ali", "typed in the console", "10.0.0.1")
        assert w.stopped == [("s1", "ali")] and not can.finished, w.stopped
        assert w.audits[-1] == ("assistant_takeover", "board-a: typed in the console, from "
                                "assistant-token:rig", "ali")
        n = len(w.audits)
        for _ in range(50):
            d.person_acted(A, "ali", "typed in the console")
        assert len(w.audits) == n and d.owns_job(rig.id, "s1", "serial")   # (still its own)
        # the token
        d.token_changed(other.id)
        assert not can.finished
        d.token_changed(rig.id)
        assert can.finished and can.why == "Stopped by the desk (its token was changed)."
        # all of them
        await asyncio.sleep(D.PERSON_S)
        await start("s2")
        can = await start("c2", BUS, kind="can")
        pausing = asyncio.ensure_future(d.pause("root"))
        await ticks(1)
        assert w.stopped[-1] == ("s2", "root") and can.finished, "at once, before the save"
        await pausing
        assert not d.may_go_on(rig.id)
        await d.resume("root")
        # noted after its permission had ended (it took a while to start): stopped then
        assert await w.code(rig, A, Action("run", "run x")) == "ok"
        d.person_acted(A, "ali", "typed")
        w.serial["s3"] = Job()
        d.note_job(rig.id, A, "s3", "serial")
        assert w.stopped[-1][0] == "s3" and d.owns_job(rig.id, "s3", "serial")
        # the time to act over: what runs ends (the sweep), and a repeat may not go on
        await asyncio.sleep(D.PERSON_S)
        await start("s4")
        rig.act_until = time.time() - 1
        assert not d.may_go_on(rig.id)
        await asyncio.sleep(D.SWEEP_S + 0.1)
        assert w.stopped[-1][0] == "s4", w.stopped
        # what is remembered is bounded
        for i in range(D.JOBS_KEPT + 50):
            d._remember(("serial", f"n{i}"), rig.id)
        assert len(d._ended) == D.JOBS_KEPT
    run(go, token(lines=(A, BUS)), token("other"))

    async def port(w: World) -> None:
        """A stopped job lets go of the port before a person's action goes on, or not at all."""
        d, rig = w.desk, w.config.assistant_tokens[0]
        for ends_in, waited in ((0.3, 0.3), (60, D.STOP_WAIT_S)):
            await w.code(rig, A, Action("run", "x"))
            job = w.serial["j"] = Job()
            job.task = asyncio.ensure_future(asyncio.sleep(ends_in))
            d.note_job(rig.id, A, "j", "serial")
            start = w.loop.time()
            await d.step_in(A, "ali", "typed")
            assert abs(w.loop.time() - start - waited) < 0.01, w.loop.time() - start
            assert d.stopping(A) is (ends_in > 1)
            await job.task
            await ticks()
            assert not d.stopping(A) and not d._stopping
            start = w.loop.time()
            await d.step_in(A, "ali", "typed")
            assert w.loop.time() == start
            await asyncio.sleep(D.PERSON_S)
    run(port, token())
    print("jobs: end with the line, the token, all of them, the time to act; one noted too "
          "late; whose they are; a person waits for the port, not for ever  OK")


def test_person_is_cheap() -> None:
    async def go(w: World) -> None:
        d = w.desk
        start = time.perf_counter()
        for _ in range(20000):
            d.person_acted(A, "ali", "typed in the console")
        took = time.perf_counter() - start
        assert took < 2.0, f"20000 keys took {took:.2f} s"
        assert not d.activity and not w.audits   # (no assistant was there)
        # every line a person acted on in the last minute counts, however many there are ...
        for i in range(3000):
            d.person_acted(f"m-{i}", "ali", "x")
        for i in (0, 1500, 2999):
            v = d.line_view(f"m-{i}")
            assert v["taken_over_by"] == "ali" and 59 < v["taken_over_s"] <= 60, (i, v)
        # ... and what was longer ago is forgotten
        await asyncio.sleep(60)
        v = d.line_view("m-2999")
        assert (v["taken_over_by"], v["taken_over_s"], v["reserved"], v["kept_off"]) == \
            ("", 0.0, None, False), v
        for i in range(4000):
            d.person_acted(f"m-later{i}", "ali", "x")
        assert "m-0" not in d._acted and len(d._acted) == 4000, len(d._acted)
    run(go, token())
    print("a person's key: cheap, bounded, nothing noted where no assistant is  OK")


def test_sweep() -> None:
    async def go(w: World) -> None:
        d, rig = w.desk, w.config.assistant_tokens[0]
        ali = w.config.get_user("ali")

        def gone_account():
            w.config.users.remove(ali)

        def line_gone():
            w.config.mappings = [m for m in w.config.mappings if m.id != A[2:]]

        def paused():
            w.config.assistants_paused = True

        for i, change in enumerate((
                gone_account, lambda: setattr(rig, "expires", time.time() - 1),
                lambda: setattr(rig, "lines", (B,)), paused,
                lambda: w.config.assistants_kept_off.update({A: 0}), line_gone)):
            d.reserve(rig, A, "", 60)
            await w.code(rig, A, Action("run", "x"))
            jid = f"j{i}"
            w.serial[jid] = Job()
            d.note_job(rig.id, A, jid, "serial")
            ask = asyncio.ensure_future(w.code(rig, A, Action("control", "reset"), wait_s=50))
            await ticks()
            change()
            await asyncio.sleep(D.SWEEP_S + 0.1)
            assert w.stopped[-1][0] == jid and not d._lines, (i, w.stopped)
            assert ask.done() and ask.result() in ("revoked", "no_right", "paused", "kept_off"), i
            if ali not in w.config.users:
                w.config.users.append(ali)
            rig.expires, rig.lines, w.config.assistants_paused = 0.0, (A,), False
            w.config.assistants_kept_off.clear()
        await asyncio.sleep(10)
        assert d._timer is None, "nothing left: no more sweeping"
    run(go, token("mine", user="ali", rights={"read": "free", "send": "free", "run": "free",
                                                 "control": "ask"}))
    print("the sweep: an account or a line gone, a token expired or edited, config.json read "
          "again  OK")


# ---------------------------------------------------------------------------- the settings
def test_kept_off_and_the_clock() -> None:
    async def go(w: World) -> None:
        d, rig = w.desk, w.config.assistant_tokens[0]
        real = time.time
        await d.keep_off(A, 1, "ali")
        until = d.kept_off(A).until
        for step in (12 * 3600, -12 * 3600):   # (set while it runs: an hour stays an hour)
            with mock.patch.object(time, "time", lambda step=step: real() + step):
                assert await w.code(rig) == "kept_off"
                w.fail = "disk full"
                d.clock_stepped()
                await asyncio.gather(*d._tasks)
                assert w.config.assistants_kept_off == {A: until}
                assert await w.code(rig) == "kept_off"
                w.fail = ""
                d.clock_stepped()
                await asyncio.gather(*d._tasks)
                assert w.config.assistants_kept_off == {A: d.kept_off(A).until}
                until = d.kept_off(A).until
                assert abs(until - real() - step - 3600) < 10, until
        await asyncio.sleep(3601)
        assert await w.code(rig) == "ok" and d.kept_off(A) is None
        # config.json was edited meanwhile: what it says then
        w.config.assistants_kept_off = {A: 0}
        assert await w.code(rig) == "kept_off" and await d.let_on(A, "ali")
        # said before the start: by the computer's clock
        w.config.assistants_kept_off = {A: int(real()) + 60}
        assert await w.code(rig) == "kept_off" and d.kept_off(A).by == ""
        with mock.patch.object(time, "time", lambda: real() + 61):
            assert await w.code(rig) == "ok"
        d.clock_stepped()
        assert not d._tasks, "nothing was said since the start: nothing to write"
    run(go, token())


def test_let_on_together() -> None:
    """Changes of several lines whose saves wait for each other: each one counts."""
    async def go(w: World) -> None:
        d, rig = w.desk, w.config.assistant_tokens[0]
        for line in (A, B, BUS):
            await d.keep_off(line, 0, "ali")
        assert await asyncio.gather(*(d.let_on(line, "ali") for line in (A, B, BUS))) == [True] * 3
        assert w.config.assistants_kept_off == {} and not d._off, w.config.assistants_kept_off
        assert await w.code(rig) == "ok"
        # one is let on while another is kept off, and while the clock is set
        await d.keep_off(A, 0, "ali")
        await d.keep_off(B, 1, "ali")
        await asyncio.gather(d.let_on(A, "ali"), d.keep_off(BUS, 0, "eve"))
        assert set(w.config.assistants_kept_off) == {B, BUS} and d.kept_off(A) is None
        on = asyncio.ensure_future(d.let_on(B, "ali"))
        await asyncio.sleep(0)
        d.clock_stepped()
        await on
        await asyncio.gather(*d._tasks)
        assert set(w.config.assistants_kept_off) == {BUS} and d.kept_off(B) is None
        # the request is gone before its save has ended: the line is open all the same
        w.audits.clear()
        on = asyncio.ensure_future(d.let_on(BUS, "eve"))
        await asyncio.sleep(0.005)
        on.cancel()
        await asyncio.gather(*d._tasks)
        assert w.config.assistants_kept_off == {} and d.kept_off(BUS) is None
        assert w.audits == [("assistant_let_on", "car", "eve")], w.audits
        # not saved: it stays off
        await d.keep_off(A, 0, "ali")
        w.fail = "disk full"
        with contextlib.suppress(D.NotSaved):
            await d.let_on(A, "ali")
        assert d.kept_off(A) is not None and await w.code(rig) == "kept_off"
    run(go, token())


def test_asks_what_it_also_does() -> None:
    """A saved run that resets the device needs no right to reset; where the token asks before a
    reset, it asks too."""
    reset = D.Action("run", "run the saved sequence", asks=("control",))

    async def go(w: World) -> None:
        d, (asks, free, none) = w.desk, w.config.assistant_tokens
        assert await w.code(free, action=reset) == "ok"
        assert await w.code(none, line=B, action=reset) == "ok"
        assert await w.code(asks, line=BUS, action=D.Action("run", "run another")) == "ok"
        assert await w.code(asks, line=BUS, action=reset) == "waiting"
        (ask,) = d.waiting()
        assert ask.right == "control" and ask.action.kinds == ("run", "control"), ask
        assert d.answer(ask.id, D.WHILE, "ali", right="control") == ""
        assert await w.code(asks, line=BUS, action=reset) == "ok"
        assert await w.code(asks, line=BUS, action=reset) == "ok", "for 15 minutes"
    rights, lines = {"read": "free", "run": "free"}, (A, B, BUS)
    run(go, token("asks", lines=lines, rights={**rights, "control": "ask"}),
        token("free", lines=lines, rights={**rights, "control": "free"}),
        token("none", lines=lines, rights=rights))


def test_settings() -> None:
    async def go(w: World) -> None:
        d, rig = w.desk, w.config.assistant_tokens[0]
        w.fail = "disk full"
        try:
            await d.pause("root")
            raise AssertionError("said to be saved")
        except NotSaved as e:
            assert e.why == "disk full"
        assert d.paused and await w.code(rig) == "paused" and not w.config.assistants_paused
        w.fail = ""
        await d.resume("root")
        assert not d.paused and await w.code(rig) == "ok"
        await d.resume("root")   # (nothing to do)
        await d.pause("root")
        assert w.config.assistants_paused and d.paused
        w.fail = "disk full"
        try:
            await d.resume("root")
            raise AssertionError("resumed")
        except NotSaved:
            assert d.paused
        w.fail = ""
        # paused again while the resume is being saved: paused
        resuming = asyncio.ensure_future(d.resume("root"))
        await ticks(2)
        pausing = asyncio.ensure_future(d.pause("ali"))
        await asyncio.gather(resuming, pausing)
        assert d.paused and w.config.assistants_paused
        await d.resume("root")
        # the click's request goes away at once: it is saved all the same
        pausing = asyncio.ensure_future(d.pause("root"))
        await ticks(2)
        pausing.cancel()
        await asyncio.sleep(1)
        assert w.config.assistants_paused
        await d.resume("root")
        # keep off: for a while, for good, back on
        await d.keep_off(A, 8, "ali")
        v = d.line_view(A)
        assert v["kept_off"] and abs(v["kept_off_until"] - time.time() - 8 * 3600) < 5, v
        assert w.config.assistants_kept_off == {A: v["kept_off_until"]}
        assert list(d.kept_off_lines()) == [A]
        await asyncio.sleep(8 * 3600 + 1)
        assert not d.line_view(A)["kept_off"] and await w.code(rig) == "ok"
        await d.keep_off(A, 0, "ali")
        assert w.config.assistants_kept_off == {A: 0} and d.line_view(A)["kept_off_until"] == 0
        assert await w.code(rig) == "kept_off"
        w.saved_lines = {"m-back"}   # (deleted live only: a restart brings it back)
        w.config.assistants_kept_off.update({"m-longgone": 0, "m-back": 0, B: 1, BUS: 2 ** 32})
        assert await d.let_on(A, "ali") and not await d.let_on(A, "ali")
        assert w.config.assistants_kept_off == {"m-back": 0, BUS: 2 ** 32}, \
            "a line that is gone, and a time that is over, go with the next change"
        assert await d.let_on(BUS, "ali") and w.config.assistants_kept_off == {"m-back": 0}
        w.config.assistants_kept_off = {}
        assert await w.code(rig) == "ok"
        # the last click counts, also while the one before is being saved
        off, on = asyncio.ensure_future(d.keep_off(A, 1, "ali")), None
        await ticks(2)
        off2 = asyncio.ensure_future(d.keep_off(A, 8, "eve"))
        await asyncio.gather(off, off2)
        assert w.config.assistants_kept_off[A] == d.line_view(A)["kept_off_until"] \
            > time.time() + 7 * 3600
        on = asyncio.ensure_future(d.let_on(A, "ali"))
        await ticks(2)
        await d.keep_off(A, 0, "eve")
        await on
        assert await w.code(rig) == "kept_off" and w.config.assistants_kept_off == {A: 0}
        await d.let_on(A, "ali")
        w.fail = "disk full"
        try:
            await d.keep_off(A, 0, "ali")
            raise AssertionError("said to be saved")
        except NotSaved:
            assert await w.code(rig) == "kept_off"   # (off all the same)
    run(go, token())
    test_kept_off_and_the_clock()

    # config.json: written only when set, kept by a restart, dropped by an older release
    plain = AppConfig.from_dict({})
    assert "assistants_paused" not in plain.to_dict() and \
        "assistants_kept_off" not in plain.to_dict()
    soon = int(time.time()) + 600
    cfg = AppConfig.from_dict({"assistants_paused": True,
                               "assistants_kept_off": {A: soon, BUS: 0}})
    assert cfg.assistants_paused is True and not cfg.load_notes, cfg.load_notes
    assert AppConfig.from_dict(cfg.to_dict()).to_dict()["assistants_kept_off"] == {A: soon, BUS: 0}
    # a hand-edited value never lets them on by mistake
    for value, on in (("true", True), ("yes", True), (1, True), (0, False), (None, False)):
        got = AppConfig.from_dict({"assistants_paused": value}).assistants_paused
        assert bool(got) is on, (value, got)
    lines = {"mappings": [{"id": A[2:], "name": "Board"}, {"id": B[2:], "name": "Twin"},
                          {"id": "cc", "name": "Twin"}]}
    for value, kept, notes in (
            ({A: "soon"}, {A: 0}, 1), ({A: "2026-12-27T08:00"}, {A: 0}, 1), ({A: -5}, {A: 0}, 1),
            ({A: None, B: True}, {A: 0, B: 0}, 2), ({A: float("nan"), B: 1e300}, {A: 0, B: 0}, 2),
            ({A: soon * 1000}, {A: 0}, 1), ({A: [soon]}, {A: 0}, 1), ({A: soon + 0.5}, {A: soon + 1}, 1),
            ([A, B, A], {A: 0, B: 0}, 3), (A, {A: 0}, 1), ([A, 7, None, "../x", "m-"], {A: 0}, 5),
            ({"Board": soon}, {A: soon}, 1), ({A[2:]: soon}, {A: soon}, 1),
            ({"Twin": soon}, {B: soon, "m-cc": soon}, 1), ({A: soon, "Board": 0}, {A: 0}, 1),
            ({"m-deleted": soon}, {"m-deleted": soon}, 0), (5, {}, 1), (True, {}, 1), (None, {}, 0),
            ({"Nobody": 0, "": 0}, {}, 2)):
        got = AppConfig.from_dict({**lines, "assistants_kept_off": value})
        assert got.assistants_kept_off == kept, (value, got.assistants_kept_off)
        said = [n for n in got.load_notes if n.startswith("assistants_kept_off")]
        assert len(said) == notes, (value, said)

    folder = tempfile.mkdtemp(prefix="s2n-desk-")
    try:
        path = os.path.join(folder, "config.json")

        async def real() -> None:
            state = AppState(ConfigStore(path), AppConfig.from_dict(
                {"mappings": [{"id": A[2:], "name": "board-a", "serial": {"port": "/dev/ttyS2N"},
                               "network": {"port": 45901}}]}))
            await state.desk.pause("root", "10.0.0.1")
            for hours in (0, 8):
                await state.desk.keep_off(A, hours, "root")
                until = state.desk.kept_off(A).until
                again = AppState(ConfigStore(path), ConfigStore(path).load())
                assert again.desk.paused and list(again.desk.kept_off_lines()) == [A]
                assert again.desk.kept_off(A).until == until and bool(until) is bool(hours)
            state.desk.close()
            with mock.patch.object(time, "time", return_value=until + 1.0):
                assert again.desk.kept_off(A) is None and state.desk.kept_off(A) is not None
            # the clock was behind when it was said, and is set right: so is what is saved
            real, step = time.time, 12 * 3600
            state.clockwatch.look()
            with mock.patch.object(time, "time", lambda: real() + step):
                state.clockwatch._wall = time.time
                state.clockwatch.look()
                await asyncio.gather(*state.desk._tasks)
                assert abs(state.desk.kept_off(A).until - until - step) <= 2
                again = AppState(ConfigStore(path), ConfigStore(path).load())
                assert again.desk.kept_off(A).until == state.desk.kept_off(A).until
            await again.desk.resume("root")
            assert ConfigStore(path).load().assistants_paused is False
            audit = open(again.audit_path, encoding="utf-8").read()
            assert "\tassistant_pause_all\t" in audit and "\tassistant_keep_off\t" in audit, audit
        asyncio.run(real())
        from tests._asgi import _close_loggers
        _close_loggers()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("the settings: at once, also unsaved; kept over a restart; the last click counts  OK")


def test_shown() -> None:
    assert D.shown_bytes(b"re\\boot \x1b[0m\r\n\t\xc5\x9f\x00~") == \
        "re\\\\boot \\x1b[0m\\r\\n\\t\\xc5\\x9f\\x00~"
    for data, text in ((b" ", "\\x20"), (b"", ""), (b" a  b  ", "\\x20a  b\\x20\\x20"),
                       (b"ls \r", "ls \\r"), (b"   ", "\\x20" * 3)):
        assert D.shown_bytes(data) == text, (data, D.shown_bytes(data))
    print("the exact bytes as text  OK")


# ---------------------------------------------------------------------------- calls under way
class Port:
    """What a call has while it runs: `work` holds it for `seconds`."""

    def __init__(self) -> None:
        self.held, self.sent = False, []

    async def work(self, seconds=30.0, say="answer"):
        self.held = True
        try:
            await asyncio.sleep(seconds)
            return say
        finally:
            self.held = False


async def ended(call, port=None) -> Refused:
    """Why `call` was ended, at once and with the port let go."""
    at = asyncio.get_running_loop().time()
    try:
        got = await call
    except Refused as e:
        assert asyncio.get_running_loop().time() == at, "not at once"
        assert port is None or not port.held
        return e
    raise AssertionError(f"it went on: {got}")


def test_calls() -> None:
    rig, other = token(rights={"read": "free", "send": "free", "control": "ask"}), token("other")

    async def go(w: World) -> None:
        d, port = w.desk, Port()
        w.lines_changed = d.lines_changed

        async def start(tok=rig, action=SEND, line=A):
            turn = await d.permit(tok, line, action)
            call = asyncio.ensure_future(d.during(turn, port.work()))
            await ticks()
            assert port.held and d.lost(turn) is None
            return turn, call

        # nothing comes: its result, its error; whoever waits for it is cancelled
        turn = await d.permit(rig, A, SEND)
        assert await d.during(turn, port.work(70)) == "answer" and d.reservation(A)
        await ticks()
        assert not d._lines[A].calls
        try:
            await d.during(turn, port.work("no"))
            raise AssertionError
        except TypeError:
            pass
        turn, call = await start()
        call.cancel()
        await asyncio.wait({call})
        assert call.cancelled() and not port.held and d.lost(turn) is None
        # it keeps the line while it runs, also when the token gives it back
        turn, call = await start()
        assert d.release(rig, A) and await w.code(other) == "reserved" and d.at_work()
        d.person_acted(A, "ali", "typed")
        assert (await ended(call, port)).code == "taken_over"
        # each way it ends
        for code, end, undo in (
                ("taken_over", lambda: d.person_acted(A, "ali", "typed"), None),
                ("kept_off", lambda: d.keep_off(A, 1, "ali"), lambda: d.let_on(A, "ali")),
                ("paused", lambda: d.pause("ali"), lambda: d.resume("ali"))):
            d._acted.clear()
            turn, call = await start()
            if undo is None:
                end()
                assert d.stopping(A) and port.held   # (let go of before a person's key)
                await d.settled(A)
                assert not port.held and not d.stopping(A)
                why = await ended(call, port)
            else:
                did = asyncio.ensure_future(end())
                why = await ended(call, port)
                await did
            assert why.code == code and d.lost(turn) is why, why
            if undo is not None:
                await undo()
            assert d.lost(turn) is why, "over once, over for good"
        assert d.activity[-1].result == "resumed" and not d._reading
        # the token: its right for this, the line, all of it; another call of it changes nothing
        d._acted.clear()
        for change, code in (({"rights": {"read": "free", "control": "free"}}, "revoked"),
                             ({"lines": (B,)}, "no_right"), ({"paused": True}, "paused"),
                             ({"act_until": 1.0}, "act_ended"), ({"expires": 1.0}, "revoked")):
            turn, call = await start()
            w.config.assistant_tokens[0] = new = D.aitokens.replaced(rig, **change)
            d.token_changed(rig.id)
            assert (await ended(call, port)).code == code, code
            if code == "revoked" and "rights" in change:   # (what is left to it)
                await d.permit(new, A, Action("control", "reset"))
                assert d.still_mine(rig.id, A) and d.lost(turn).code == "revoked"
                d.release(new, A)
            w.config.assistant_tokens[0] = rig
        # ... also when nobody told the desk, or its time runs out
        for change, code in (({"rights": {"read": "free"}}, "no_right"),
                             ({"expires": time.time() + 3}, "revoked")):
            turn, call = await start()
            w.config.assistant_tokens[0] = D.aitokens.replaced(rig, **change)
            real, began = time.time, w.loop.time()
            with mock.patch.object(time, "time", lambda: real() + w.loop.time() - began):
                try:
                    await call
                    raise AssertionError(code)
                except Refused as e:
                    assert e.code == code and w.loop.time() - began < 4, (e.code, e)
            w.config.assistant_tokens[0] = rig
        # a stop of ser2netweb
        turn, call = await start()
        d.close()
        why = await ended(call, port)
        assert why.code == "paused" and "stopping" in why.text, why
        d.open()
        # one that missed its cancellation is told again; it never goes on for long
        async def deaf():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(50)
            await asyncio.sleep(50)
        turn = await d.permit(rig, A, SEND)
        call = asyncio.ensure_future(d.during(turn, deaf()))
        await ticks()
        began = w.loop.time()
        d.person_acted(A, "ali", "typed")
        await d.settled(A)
        assert w.loop.time() - began <= D.STOP_WAIT_S
        await asyncio.wait({call})
        assert w.loop.time() - began <= D.STOP_WAIT_S + 1 and call.exception().code == "taken_over"

    run(go, rig, other)
    print("a call under way: ends at once with the line or the token, and lets the port go  OK")


def test_reading() -> None:
    rig = token(rights={"read": "free", "send": "free"})

    async def go(w: World) -> None:
        d, port = w.desk, Port()

        async def start(line=A, right="read"):
            call = asyncio.ensure_future(d.during(d.reading(rig, line, right), port.work()))
            await ticks()
            return call
        # a person on the line, or no assistant there: it goes on
        call = await start()
        d.person_acted(A, "ali", "typed")
        await d.keep_off(A, 0, "ali")
        assert await call == "answer"
        for change, code in (({"rights": {"send": "free"}}, "no_right"),
                             ({"lines": (B,)}, "no_right"), ({"paused": True}, "paused")):
            call, no_line = await start(), await start("")
            w.config.assistant_tokens[0] = D.aitokens.replaced(rig, **change)
            d.token_changed(rig.id)
            assert (await ended(call)).code == code
            if code == "paused":
                assert (await ended(no_line)).code == code
            else:
                assert await no_line == "answer"
            w.config.assistant_tokens[0] = rig
        call = await start()
        w.config.assistant_tokens.clear()
        d.token_changed(rig.id)
        assert (await ended(call)).code == "revoked"
        for line, right in ((B, "read"), (A, "run"), ("", "read")):
            try:
                d.reading(rig, line, right)
                raise AssertionError(line)
            except Refused as e:
                assert e.code == ("revoked"), e
        w.config.assistant_tokens.append(rig)
        for line, right in ((B, "read"), (A, "run")):
            try:
                d.reading(rig, line, right)
                raise AssertionError(line)
            except Refused as e:
                assert e.code == "no_right", e
        call = await start()
        await d.pause("ali")
        assert (await ended(call)).code == "paused" and not d._reading
    run(go, rig)
    print("a call that only reads: ends with its token or its right, not with a person  OK")


def test_limit_in_an_action() -> None:
    rig, other = token(), token("other")

    async def go(w: World) -> None:
        d, port = w.desk, Port()
        for seconds, code in ((50, ""), (90, "act_ended")):
            d.reserve(rig, A, "flash", 1)
            await asyncio.sleep(50)
            turn = await d.permit(rig, A, SEND)
            began = w.loop.time()
            call = asyncio.ensure_future(d.during(turn, port.work(seconds)))
            await asyncio.sleep(20)   # (the minute is over)
            assert d.still_mine(rig.id, A) and d.lost(turn) is None
            assert await w.code(other) == "reserved"
            try:
                assert await call == "answer" and not code
            except Refused as e:
                assert e.code == code and 60 <= w.loop.time() - began < 75, (e, w.loop.time())
            await asyncio.sleep(60)
            assert await w.code(other) == "ok" and d.release(other, A)
        # one that is idle, with a call that lasts: no limit yet
        d.reserve(rig, A, "", 100)
        turn = await d.permit(rig, A, SEND)
        assert await d.during(turn, port.work(700)) == "answer"
        assert not d.reservation(A).short
    run(go, rig, other)
    print("a reservation's limit in the middle of an action: that may finish, within a minute  OK")


def test_line_changed() -> None:
    rig, shy = token(lines=("*",)), token("shy", lines=("*",),
                                           rights={"read": "free", "send": "ask"})

    async def go(w: World) -> None:
        d, port, m = w.desk, Port(), w.config.get_mapping(A[2:])
        car = w.config.get_can_bus(BUS[2:])

        def new(what, name, value):
            def change():
                setattr(what, name, value)
            return change
        for line, change in (
                (A, new(m.serial, "port", "/dev/new")), (A, new(m.serial, "baudrate", 115200)),
                (A, lambda: setattr(m.serial.advanced, "rs485_enabled", True)),
                (A, new(m.network, "mode", "client")), (A, new(m.network, "remote_host", "h")),
                (BUS, new(car.adapter, "channel", "vcan1")),
                (BUS, new(car.bus, "bitrate", 125000))):
            asked = asyncio.ensure_future(w.refused(shy, line, wait_s=60))
            await ticks()
            assert len(d.waiting()) == 1
            turn = await d.permit(rig, line, SEND)
            call = asyncio.ensure_future(d.during(turn, port.work()))
            read = asyncio.ensure_future(d.during(d.reading(rig, line), port.work()))
            await ticks()
            change()
            d.lines_changed()
            assert (await ended(call)).code == (await ended(read)).code == "changed"
            assert (await asked).code == "changed" and not d.waiting()
            assert d.reservation(line) is None and d.lost(turn).code == "changed"
            assert d.activity[-1].result in ("changed", "refused:changed"), d.activity[-1]
            assert await w.code(rig, line) == "ok" and d.release(rig, line)   # (a new one)
        # nobody told the desk: the yes comes after it, or the write; the 15 minutes
        asked = asyncio.ensure_future(w.refused(shy, wait_s=60))
        await ticks()
        ask = d.waiting()[0]
        m.serial.port = "/dev/other"
        assert d.answer(ask.id, "15min", "ali") == "gone" and (await asked).code == "changed"
        asked = asyncio.ensure_future(w.refused(shy, wait_s=60))
        await ticks()
        d.answer(d.waiting()[0].id, "once", "ali")
        m.serial.port = "/dev/new"
        assert (await asked).code == "changed"
        asked = asyncio.ensure_future(w.code(shy, wait_s=60))
        await ticks()
        d.answer(d.waiting()[0].id, "15min", "ali")
        assert await asked == "ok" and await w.code(shy) == "ok"
        turn = await d.permit(shy, A, SEND)
        m.serial.parity = "E"
        assert d.lost(turn).code == "changed" and await w.code(shy) == "waiting"
        # what doesn't make it another device
        d.person_acted(A, "ali", "typed")
        d._acted.clear()
        turn = await d.permit(rig, A, SEND)
        m.name, m.options.break_ms, m.network.port = "renamed", 400, 4999
        d.lines_changed()
        assert d.lost(turn) is None and d.reservation(A)
        # a deleted one
        asked = asyncio.ensure_future(w.refused(shy, BUS, wait_s=60))
        await ticks()
        w.config.can_buses.clear()
        d.lines_changed()
        assert (await asked).code == "no_right" and not d.waiting()
    run(go, rig, shy)
    print("a line that is connected to something else: every yes, reservation and call ends  OK")


def main() -> None:
    test_refusals()
    test_approvals()
    test_answered()
    test_somebodys_job()
    test_ends_while_waiting()
    test_reservations()
    test_jobs()
    test_person_is_cheap()
    test_calls()
    test_reading()
    test_limit_in_an_action()
    test_line_changed()
    test_sweep()
    test_let_on_together()
    test_asks_what_it_also_does()
    test_settings()
    test_shown()
    print("\nPASS: the desk")


if __name__ == "__main__":
    main()
