"""What the Assistants page says became of an action that a person allowed (desk.Fate, web/routes/
assistants.py _became): no more than is known, whether the call came over REST or MCP. In the lab
of test_mcp_act.py:

  * a text cut off in the middle: how many of its bytes went out, "1,344 of 4,001" in the page's
    language;
  * a BREAK, a SysRq key or a DTR / RTS pattern that was cut short, a reset without the text that
    was to follow it;
  * a restart after which the line doesn't run: why, also when that shows a moment later;
  * CAN frames of which only some went out, or nobody knows; a job: it was started;
  * all of it went out, or nothing: that, and nothing else.

Run: python3 tests/web/test_became.py [name ...]
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._device import until
from tests.web.test_mcp_act import BOARD, CAN, ODD, OLD, B, C, Client, O, lab, raw_token, run

from ser2netweb import i18n
from ser2netweb.desk import Fate
from ser2netweb.web.routes import assistants
from ser2netweb.web.routes.can import SendBatch


def said(ask, lang: str = "en") -> str:
    """What the page says of it, without who allowed it and when."""
    token = i18n.set_language(lang)
    try:
        text = assistants._over_text(ask, "op")
    finally:
        i18n.reset(token)
    return re.sub(r"^(Allowed by you at [\d:]+\.|[\d:]+: sen izin verdin\.) ?", "", text)


async def rest(a, path: str, body=None):
    st, _h, text = await a.app._call("POST", "/api/v1" + path, None, {
        "Authorization": f"Bearer {raw_token('asks')}"}, "127.0.0.1", "127.0.0.1:8080", body)
    return st, json.loads(text)


async def allowed(a, call):
    """(the request that `call` made, once a person has allowed it)"""
    await until(lambda: a.desk.waiting() or call.done())
    assert not call.done(), call.result()
    (ask,) = a.desk.waiting()
    assert a.desk.answer(ask.id, "once", "op") == ""
    return ask


def both(a, path: str, body, tool: str, **args):
    """The same action over REST and as a tool call, each with what starts it."""
    yield "REST", lambda: asyncio.ensure_future(rest(a, path, body))
    yield "MCP", lambda: a.begin(tool, 7, "asks", Client(OLD), **args)


def fresh(a) -> None:
    for line in list(a.desk._lines):
        a.desk._end_line(line, "test", "test")
    a.desk._acted.clear()
    a.desk.unfinished._lines.clear()
    for ident in (BOARD, ODD):
        a.state.supervisor.get_runner(ident).inputs.clear()
    a.tools.acting.calls.clear()
    a.tools.acting.acts.clear()


@lab()
async def test_part_of_a_text(a):
    odd, runner = a.odd, a.state.supervisor.get_runner(ODD)
    odd.echoes = False
    was, runner.serial_instance.baudrate = runner.serial_instance.baudrate, 19200
    text = "z" * 4000
    for how, begin in both(a, f"/mappings/{ODD}/exchange", {"text": text, "timeout_s": 20},
                           "send_and_read", line=O, text=text, timeout_s=20):
        fresh(a)
        odd.heard.clear()
        call = begin()
        ask = await allowed(a, call)
        await until(lambda: len(odd.heard) > 1100)
        a.desk.person_acted(O, "op", "typed in the console")
        await asyncio.wait_for(call, 3)
        await asyncio.sleep(0.4)
        n = len(odd.heard)
        assert 1100 < n < 4000 and ask.fate == Fate(n, 4001, "byte"), (how, n, ask.fate)
        shown = f"{n // 1000},{n % 1000:03}"
        assert said(ask) == f"A part of it went out: {shown} of 4,001 bytes.", (how, said(ask))
        assert said(ask, "tr") == ("Bir bölümü gönderildi: " + shown.replace(",", ".")
                                   + " / 4.001 bayt."), said(ask, "tr")
    # all of it went out, then the wait for the answer was cut off; nothing did
    runner.serial_instance.baudrate = was
    for how, begin in both(a, f"/mappings/{ODD}/exchange", {"text": "q", "timeout_s": 20},
                           "send_and_read", line=O, text="q", timeout_s=20):
        fresh(a)
        odd.heard.clear()
        call = begin()
        ask = await allowed(a, call)
        await until(lambda: b"q" in odd.heard)
        a.desk.person_acted(O, "op", "typed in the console")
        await call
        assert said(ask) == "It went out.", (how, said(ask))
        fresh(a)
        call = begin()
        await until(a.desk.waiting)
        (ask,) = a.desk.waiting()
        a.desk.person_acted(O, "op", "typed in the console")
        await call
        assert said(ask).endswith("it was not done."), (how, said(ask))
    print("a text cut off in the middle: how much of it went out, in both languages  OK")


@lab()
async def test_cut_short(a):
    cut = "It went out, but was cut off before its end."
    port = a.state.supervisor.get_runner(BOARD).serial_instance
    a.state.config.get_mapping(BOARD).options.line_actions[0].steps = "dtr off, 3000 ms, dtr on"
    kinds = ((f"/mappings/{BOARD}/break", {"ms": 2000}, "send_break", {"ms": 2000},
              lambda: port.break_condition),
             (f"/mappings/{BOARD}/lines", {"action": "Reset"}, "set_lines", {"action": "Reset"},
              lambda: not port.dtr))
    for path, body, tool, args, begun in kinds:
        for how, begin in both(a, path, body, tool, line=B, **args):
            fresh(a)
            call = begin()
            ask = await allowed(a, call)
            await until(begun)
            await asyncio.sleep(0.1)
            a.desk.person_acted(B, "op", "typed in the console")
            await asyncio.wait_for(call, 3)
            want = r"A part of it went out: \d+ of 2,000 ms\." if (how, tool) == (
                "MCP", "send_break") else re.escape(cut)
            assert re.fullmatch(want, said(ask)), (how, tool, said(ask))
            await until(lambda: port.dtr and not port.break_condition)
    # whole: that, and nothing more
    a.state.config.get_mapping(BOARD).options.line_actions[0].steps = "dtr off, 20 ms, dtr on"
    for path, body, tool, args, _begun in ((*kinds[0][:1], {"ms": 60}, "send_break", {"ms": 60},
                                            None), kinds[1]):
        for how, begin in both(a, path, body, tool, line=B, timeout_s=0.3, **args):
            fresh(a)
            call = begin()
            ask = await allowed(a, call)
            await call
            assert said(ask) == "It went out.", (how, tool, said(ask))
    # a reset without the reply that was to follow it; a BREAK without its SysRq key
    for tool, args in (("set_lines", {"action": "Reset", "reply_when": "never", "reply": " ",
                                      "timeout_s": 20}),
                       ("send_break", {"ms": 60, "sysrq": "h"})):
        fresh(a)
        pause, a_pause = (lambda: any(c.sent for c in a.tools.acting.calls)), 0.0
        call = a.begin(tool, 8, "asks", Client(OLD), line=B, **args)
        ask = await allowed(a, call)
        await until(pause)
        await asyncio.sleep(a_pause)
        a.desk.person_acted(B, "op", "typed in the console")
        await asyncio.wait_for(call, 3)
        assert said(ask) == cut or tool == "send_break" and "A part of it" in said(ask), (
            tool, said(ask), ask.outcome)
    print("a BREAK, DTR / RTS or a reply that was cut off: said so  OK")


@lab()
async def test_reply_that_never_went(a):
    """What the reply waits for never comes: the card doesn't say that all of it went out."""
    for tool, what in (("set_lines", {"action": "Reset"}), ("send_and_read", {"text": "help"})):
        fresh(a)
        call = a.begin(tool, 7, "asks", Client(OLD), line=B, timeout_s=0.6, reply_when="never",
                       reply="x", **what)
        ask = await allowed(a, call)
        answer = (await call)[1]["result"]["content"][0]["text"]
        assert json.loads(answer)["reply_sent"] is False, answer
        assert said(ask) == "Done, but the reply was not sent: what it waits for did not come."
        assert said(ask, "tr") == "Yapıldı, ama yanıt gönderilmedi: beklediği çıktı gelmedi."
    print("a reply that never went: the card says so  OK")


@lab()
async def test_restart_that_fails(a):
    mapping = a.state.config.get_mapping(ODD)
    was = mapping.network.port
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        for how, begin in both(a, f"/mappings/{ODD}/restart", None, "restart_line", line=O):
            for port in (taken.getsockname()[1], was):
                fresh(a)
                mapping.network.port = port
                call = begin()
                ask = await allowed(a, call)
                await asyncio.wait_for(call, 20)
                late = a.desk.answered(ask.id)
                if port == was:
                    assert said(late) == "The restart was done.", (how, said(late))
                    continue
                assert re.fullmatch(r"It was restarted, but does not run: .*\b%d\b.*" % port,
                                    said(late)), (how, said(late))
                assert said(late, "tr").startswith("Yeniden başlatıldı ama çalışmıyor: ")
                st, _h, text = await a.app._call(
                    "POST", f"/api/v1/assistants/approvals/{ask.id}", None,
                    {"Authorization": f"Bearer {raw_token('operator')}"}, "127.0.0.1",
                    "127.0.0.1:8080", {"answer": "no"})
                got = json.loads(text)
                assert st == 409 and got["error"] == "answered" and got["went"] is True \
                    and got["outcome"].startswith("restarted, but it does not run: "), (st, got)
    print("a restart after which the line doesn't run: why, over REST and MCP  OK")


@lab()
async def test_frames_and_jobs(a):
    hub = a.state.can.hub(CAN)
    frames = [{"id": "1", "data": "00"}, {"id": "2", "data": ""}, {"id": "3", "data": ""}]

    # one goes out, then the bus stops sending and a person takes it: the others never go
    for how, begin in both(a, f"/can/buses/{CAN}/send?wait=20", {"frames": [
            {**f, "gap_us": 700_000} for f in frames]}, "can_send", line=C,
            frames=frames, gap_ms=700):
        fresh(a)
        call = begin()
        ask = await allowed(a, call)
        await until(lambda: a.desk._lines[C].calls)
        await asyncio.sleep(0.35)
        a.desk.person_acted(C, "op", "sent a frame")
        await asyncio.wait_for(call, 5)
        assert re.fullmatch(r"A part of it went out: [12] of 3 frames\.", said(ask)), (how, said(ask))
    assert hub is a.state.can.hub(CAN)
    # what a batch of the REST API tells of its rows
    batch = SendBatch.__new__(SendBatch)
    sent, failed, dropped = ("sent", "", 1, 1, 1), ("failed", "no-ack", 0, 0, 0), \
        ("failed", "cancelled", 0, 0, 0)
    for rows, went, fate in (
            ([sent, sent], True, None), ([sent, failed, dropped], True, Fate(1, 3, "frame")),
            ([failed, dropped], True, Fate(0, 2, "frame", unsure=True)),
            ([dropped, dropped], False, None)):
        batch.sink = type("Sink", (), {"rows": lambda _self, rows=rows: rows})()
        assert batch.told()[1:] == (went, fate), (rows, batch.told())
    ask.fate = Fate(0, 2, "frame", unsure=True)
    assert said(ask) == "It is not known whether anything went out.", said(ask)
    # a job: that it was started
    for how, begin in both(a, "/console/run", {"item": "aaaa000000000001", "mapping": BOARD},
                           "run_saved", line=B, item="aaaa000000000001"):
        fresh(a)
        call = begin()
        ask = await allowed(a, call)
        await call
        assert said(ask) == "It was started.", (how, said(ask))
        await until(lambda: not a.state.sequences.running_on(BOARD))   # (cut, it leaves a word)
    print("CAN frames of which some went out, or nobody knows; a job: it was started  OK")


if __name__ == "__main__":
    run(globals(), "what became of an action that was allowed")
