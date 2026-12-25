"""The console's step engine (ser2netweb/sequences/engine.py) at its edges, with a stand-in
link and a stand-in regex pool (matches in this process, or fails as told: no time limit
is waited for):

  * the inbox: an unknown console encoding read as UTF-8, a character split over two reads,
    nothing fed and what comes after it closed ignored, the raw bytes and the decoded text
    each kept to their bound (the oldest dropped and counted), since() before what is kept;
  * the transcript: empty entries left out, received text joined, the oldest entries
    dropped over its limit (and said so in the text file), the tail, control characters
    shown as escapes;
  * a write or BREAK the link refuses fails the step with the link's reason; a call after
    the session ended closes what it was given and raises the session's failure;
  * error patterns: one over its time limit ends the session (reason regex), a match in
    what came before the session started is not reported (a later one is);
  * an error and the prompt a step waits for in one read: the step fails, whether the error
    is a text or a regex and in whichever order they are listed (the next step's command is
    not sent, the last step's job is not "done"); a session that looks from its inbox's
    beginning;
  * a wait with no time left looks once; the last look over everything since the wait
    began is best effort when too slow (the wait times out), but a regex worker that is
    gone fails the step (regex_unavailable);
  * a sequence: a BREAK step, a text step of two lines verified from its first line, a
    step with a note, stopping a run.

Run: python3 tests/serial/test_console_engine_edges.py
"""
from __future__ import annotations

import asyncio
import inspect
import os
import re
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.sequences import engine, model
from ser2netweb.sequences.engine import Inbox, LinkError, Regex, Session, StepFailed
from ser2netweb.sequences.regexwork import RegexTimeout, RegexUnavailable


class LocalPool:
    """The regex pool's search, in this process; `fail(text, pos)` returns an exception to
    raise instead (or None). Every call recorded as (pattern, len(text), pos)."""

    def __init__(self, fail=None):
        self.fail = fail
        self.calls: list[tuple[str, int, int]] = []

    async def search(self, pattern, text, pos=0):
        self.calls.append((pattern, len(text), pos))
        if self.fail is not None and (exc := self.fail(text, pos)) is not None:
            raise exc
        m = re.compile(pattern).search(text, pos)
        return None if m is None else (m.start(), m.end(), m.groups(), m.groupdict())


class Link:
    """A device: what is written goes to `sent`; `answer(line)` feeds the inbox back when a
    line ending is written; `error` / `break_error` refuse."""

    def __init__(self, inbox=None, answer=None, error=None, break_error=None):
        self.inbox, self.answer = inbox, answer
        self.error, self.break_error = error, break_error
        self.sent = bytearray()
        self.breaks = 0
        self._line = bytearray()

    async def write(self, data):
        if self.error is not None:
            raise self.error
        self.sent += data
        for b in data:
            if b == 0x0D and self.answer is not None:
                self.inbox.feed(self.answer(self._line.decode()))
                self._line.clear()
            elif b != 0x0A:
                self._line.append(b)

    async def send_break(self):
        if self.break_error is not None:
            raise self.break_error
        self.breaks += 1


async def until(check, timeout=10.0):
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.005)


# ------------------------------------------------------------------ inbox, transcript
def test_inbox():
    """Decoding, bounds and closing of what the device sends."""
    chunks = []
    unknown = Inbox("no-such-encoding")
    unknown.on_text = chunks.append
    unknown.feed(b"\xc3")
    assert unknown.text == "" and chunks == [], "half a character waits for its rest"
    unknown.feed(b"\xa9!")
    assert unknown.text == "é!" and chunks == ["é!"] and unknown.received == 3
    inbox = Inbox("cp857", keep=100, raw_keep=10)

    async def events():
        ev = inbox.subscribe()
        inbox.feed(b"")
        assert not ev.is_set() and inbox.received == 0, "nothing fed: nobody woken"
        inbox.feed(bytes(range(0x41, 0x41 + 25)))
        assert ev.is_set()
        inbox.unsubscribe(ev)
        inbox.unsubscribe(ev)          # (twice: quiet)
    asyncio.run(events())
    assert inbox.raw == bytes(range(0x41 + 15, 0x41 + 25)) and inbox.raw_lost == 15
    assert inbox.take_raw() == bytes(range(0x41 + 15, 0x41 + 25)) and inbox.raw == b""
    inbox.feed(b"\x87" * 125)        # cp857: ç; 150 characters in all, over keep=100
    assert inbox.text == "ç" * 50 and inbox.base == 100 and inbox.end == 150, \
        (len(inbox.text), inbox.base)
    assert inbox.since(0) == inbox.text and inbox.since(140) == "ç" * 10
    assert inbox.raw_lost == 15 + 115 and len(inbox.raw) == 10
    inbox.close("")
    assert inbox.closed == "closed"
    inbox.close("again")
    assert inbox.closed == "closed", "the first reason stays"
    inbox.feed(b"more")
    assert inbox.received == 150 and inbox.end == 150, "nothing kept after it closed"
    print("inbox: unknown encoding as UTF-8, a split character, bounds on text and raw "
          "bytes (dropped, counted), closed: nothing more kept  OK")


def test_transcript():
    """Bounded entries, joined received text, the tail and the text file."""
    t = engine.Transcript(limit=10)
    t.add("sent", "")
    assert not t.entries
    t.add("sent", "abcdef")
    t.add("step", "ghijkl")
    assert [e[2] for e in t.entries] == ["ghijkl"] and t.dropped == 6 and t.size == 6
    t.add("received", "a\x01\tb")
    t.add("received", "\r\nc")
    assert [e[1:] for e in t.entries][-1] == ("received", "a\x01\tb\r\nc"), "joined"
    assert t.dropped == 12 and t.size == 7, (t.dropped, t.size)
    big = engine.Transcript(limit=4)
    big.add("note", "longer than the limit")
    assert len(big.entries) == 1 and big.dropped == 0, "the last entry stays"
    t.limit = 1000
    t.add("error", "bad\x1b")
    t.add("odd", "kind")
    tail = t.tail(2)
    assert [(e["kind"], e["text"]) for e in tail] == [("error", "bad\x1b"), ("odd", "kind")]
    assert all(isinstance(e["t"], float) and abs(e["t"] - time.time()) < 60 for e in tail)
    assert len(t.tail()) == len(t.entries)
    text = t.render("job 1")
    lines = text.splitlines()
    assert lines[0] == "job 1" and lines[1] == f"[... {t.dropped} characters of the " \
                                               "beginning left out]", lines[:2]
    body = [line.split(" ", 2)[2] for line in lines[2:]]
    assert body == ["<< a\\x01\\tb", "<< c", "!! bad\\x1b", "-- kind"], body
    received = engine.Transcript()
    received.add("received", "x" * 4096)
    received.add("received", "y")
    assert len(received.entries) == 2, "a received entry of 4096 characters is not joined"
    assert received.render().count("<< ") == 2 and received.render().endswith("<< y\n")
    print("transcript: empty left out, received joined (up to 4096), oldest dropped and "
          "counted, tail, escapes in the text file  OK")


def test_step_result():
    sr = engine.StepResult(2, "wait", "wait “x”", note="the prompt", state="failed",
                           detail="timeout", started=1700000000.12345, ms=17)
    assert sr.to_dict() == {"index": 2, "type": "wait", "shown": "wait “x”",
                            "state": "failed", "note": "the prompt", "detail": "timeout",
                            "started": 1700000000.123, "ms": 17}
    assert engine.StepResult(0, "delay", "delay 1 s").to_dict() == {
        "index": 0, "type": "delay", "shown": "delay 1 s", "state": "pending"}
    print("step result: note, detail, start time and duration in its dict  OK")


# ------------------------------------------------------------------ the session
def test_link_errors_and_race():
    """A write or BREAK the link refuses fails with its reason (nothing counted as sent);
    after the session ended, race() closes the coroutine it was given and raises."""
    async def main():
        sent = []
        inbox = Inbox()
        s = Session(Link(error=LinkError("port", "the port is not open")), inbox,
                    on_sent=sent.append, regex_pool=LocalPool())
        try:
            await s.send(b"abc", "abc")
            raise AssertionError("written")
        except StepFailed as e:
            assert e.reason == "port" and e.detail == "the port is not open", e
        assert s.bytes_sent == 0 and sent == []
        await s.write(b"")             # (nothing to write: the link is not asked)
        s = Session(Link(break_error=LinkError("mapping_stopped", "the mapping stopped")),
                    inbox, regex_pool=LocalPool())
        try:
            await s.send_break()
            raise AssertionError("a BREAK sent")
        except StepFailed as e:
            assert e.reason == "mapping_stopped" and "stopped" in e.detail
        assert [e[1:] for e in s.transcript.entries] == [("sent", "BREAK")]
        s.stop("cancelled", "a user cancelled it")
        coro = asyncio.sleep(10)
        try:
            await s.race(coro)
            raise AssertionError("ran after the session ended")
        except StepFailed as e:
            assert e.reason == "cancelled" and e.detail == "a user cancelled it"
        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED, "left unawaited"
        s.stop("other")
        assert s.failure.reason == "cancelled", "the first reason stays"
        for call in (s.send(b"x"), s.send_line("x"), s.send_break(), s.delay(1)):
            try:
                await call
                raise AssertionError("ran after the session ended")
            except StepFailed as e:
                assert e.reason == "cancelled"
        await s.close()
    asyncio.run(main())
    print("link errors: write / BREAK refused with the link's reason, nothing counted; "
          "after a stop every call raises it, race() closes its coroutine  OK")


def test_error_patterns():
    """An error regex over its time limit ends the session (reason regex); a match in what
    came before the session is not reported, one after it is."""
    async def main():
        inbox = Inbox()
        pool = LocalPool(fail=lambda text, pos: RegexTimeout("over"))
        s = Session(Link(), inbox, errors=[("", r"ERR\d")], regex_pool=pool)
        s.start()
        inbox.feed(b"output\n")
        await until(lambda: s.failure is not None)
        assert s.failure.reason == "regex" and "took longer than 100 ms" in s.failure.detail
        await s.close()

        inbox = Inbox()
        inbox.feed(b"ERR1 from an earlier job\n")
        pool = LocalPool()
        s = Session(Link(), inbox, errors=[("", r"ERR\d"), ("Unknown command", "")],
                    regex_pool=pool)
        s.start()
        inbox.feed(b"fine\n")
        await until(lambda: len(pool.calls) >= 2)
        await asyncio.sleep(0.02)
        assert s.failure is None, s.failure
        assert pool.calls[0][2] == 0 and pool.calls[1][2] == 4, \
            "looked again after the old match, which is skipped"
        inbox.feed(b"x ERR2 y\n")
        await until(lambda: s.failure is not None)
        assert s.failure.reason == "error_pattern" and "“ERR2”" in s.failure.detail, s.failure
        await s.close()

        # an error regex with a lookahead whose text comes in the next read: reported as
        # when it comes in one read
        for reads in ([b"kernel panic: oops\n"], [b"kernel panic", b": oops\n"],
                      [b"kernel pan", b"ic", b": oops\n"]):
            inbox, pool = Inbox(), LocalPool()
            s = Session(Link(), inbox, errors=[("", r"panic(?=:)")], regex_pool=pool)
            s.start()
            for data in reads:         # (each read looked at before the next comes)
                looked = len(pool.calls)
                inbox.feed(data)
                await until(lambda: len(pool.calls) > looked or s.failure is not None)
            await until(lambda: s.failure is not None)
            assert s.failure.reason == "error_pattern" and "“panic”" in s.failure.detail, \
                (reads, s.failure)
            await s.close()
        # ... but not one in what came before the session, even with its lookahead after
        inbox, pool = Inbox(), LocalPool()
        inbox.feed(b"old panic")
        s = Session(Link(), inbox, errors=[("", r"panic(?=:)")], regex_pool=pool)
        s.start()
        inbox.feed(b": from before\n")
        await until(lambda: len(pool.calls) >= 2)   # (found, passed over, looked on)
        await asyncio.sleep(0.02)
        assert s.failure is None and pool.calls[1][2] == 9, (s.failure, pool.calls)
        await s.close()

        inbox = Inbox()
        inbox.feed(b"Unknown command from before\n")
        s = Session(Link(), inbox, errors=[("Unknown command", "")], regex_pool=LocalPool())
        s.start()
        inbox.feed(b"Unknown comm")
        await asyncio.sleep(0.02)
        assert s.failure is None, "a literal before the session is not reported"
        inbox.feed(b"and\n")
        await until(lambda: s.failure is not None)
        assert "Unknown command" in s.failure.detail
        await s.close()
    asyncio.run(main())
    print("error patterns: a slow error regex ends the session (regex); what came before "
          "the session is not reported, a match after it (also across two reads, also a "
          "lookahead that needed the next read) is  OK")


class SlowPool(LocalPool):
    """The worker takes a moment for each search."""

    async def search(self, pattern, text, pos=0):
        await asyncio.sleep(0.02)
        return await super().search(pattern, text, pos)


def test_error_with_the_prompt():
    """An error that comes in the same read as the prompt fails the step that waited for the
    prompt, although a regex is still being searched when the wait has its match."""
    async def run(errors, steps):
        inbox = Inbox()
        link = Link(inbox, answer=lambda line: b"\r\n## Error: flash write failed\r\n=> ")
        seq = model.parse_sequence({"name": "e", "errors": errors, "steps": steps})
        s = Session(link, inbox, errors=model.compile_errors(seq), regex_pool=SlowPool())
        res = await asyncio.wait_for(
            engine.SequenceRun(s, model.compile_sequence(seq, {})).run(), 30)
        return res, bytes(link.sent)

    async def main():
        send, wait = {"type": "send", "text": "run update"}, {"type": "wait", "text": "=> "}
        regex, text = {"regex": "## Error.*"}, {"text": "## Error"}
        for errors in ([regex], [text], [{"regex": "never"}, text], [text, {"regex": "never"}]):
            res, _sent = await run(errors, [send, wait])
            assert (res.state, res.reason) == ("failed", "error_pattern"), (errors, res.state)
            res, sent = await run(errors, [send, wait, {"type": "send", "text": "saveenv"}])
            assert res.state == "failed" and b"saveenv" not in sent, (errors, res.state, sent)
        res, _sent = await run([{"regex": "never"}], [send, wait])
        assert res.state == "done", res.to_dict()
        # what came before the session was made, for a session that looks from the beginning
        inbox = Inbox()
        inbox.feed(b"READY\r\n")
        s = Session(Link(), inbox, regex_pool=LocalPool())
        s.from_beginning()
        assert (await s.wait("READY", 0)).start == 0
        await s.close()
    asyncio.run(main())
    print("an error in the read that brings the prompt fails the step (a text or a regex, in "
          "any order): the next command is not sent; a session from its inbox's beginning  OK")


def test_transcript_times():
    """Each received line has the time it began (within TRANSCRIPT_JOIN_S), however short
    the lines are and also when each answer ends with a prompt (no line end)."""
    clock = [1_000.0]
    with mock.patch.object(engine, "time", mock.Mock(
            wraps=time, time=lambda: 1_700_000_000 + clock[0], monotonic=lambda: clock[0])):
        for answer in ("T={0}\r\n", "\r\nT={0}\r\n=> "):
            t = engine.Transcript()
            for n in range(100):
                clock[0] = 1_000.0 + 60 * n
                for part in answer.format(n).partition("="):   # (in pieces, 0.1 s apart)
                    t.add("received", part)
                    clock[0] += 0.1
            at = {}
            for ts, _kind, text in t.entries:
                for line in text.split("\n"):
                    if "T=" in line:
                        at[int(line.partition("T=")[2])] = ts - 1_700_001_000.0
            late = [(n, round(at[n] - 60 * n)) for n in range(100) if abs(at[n] - 60 * n) > 1.5]
            assert not late, (answer, late[:3])
            assert "".join(e[2] for e in t.entries) == "".join(
                answer.format(n) for n in range(100))
        # a device that never ends a line: each answer its own time
        t = engine.Transcript()
        for n in range(20):
            clock[0] = 9_000.0 + 60 * n
            t.add("received", f"T={n}")
            clock[0] += 0.1
            t.add("received", ";")
        assert [(e[0] - 1_700_009_000.0, e[2]) for e in t.entries] == [
            (60.0 * n, f"T={n};") for n in range(20)], list(t.entries)[:3]
        # many short entries stay bounded too
        t = engine.Transcript(limit=10_000)
        for n in range(5000):
            clock[0] += 5
            t.add("received", "x\n")
        assert len(t.entries) <= 10_000 / engine.TRANSCRIPT_COST and t.dropped > 0
    print("transcript times: a line's own time for a poll every minute, with and without a "
          "prompt after each answer; short entries bounded  OK")


def test_wait_edges():
    """A wait with no time left looks once and times out; the last look over everything
    since the wait began may be too slow (the wait just times out) but a worker that is
    gone fails the step."""
    async def main():
        inbox = Inbox()
        pool = LocalPool()
        s = Session(Link(), inbox, regex_pool=pool)
        try:
            await s.wait(Regex("never"), 0)
            raise AssertionError("found")
        except StepFailed as e:
            assert e.reason == "timeout" and "did not come within 0 s" in e.detail, e
        assert len(pool.calls) == 2, pool.calls   # (a look, and the last one: nothing new)
        inbox.feed(b"x")
        try:
            await s.verify("absent", 0)
            raise AssertionError("found")
        except StepFailed as e:
            assert e.reason == "verify" and "was not in the output within 0 s" in e.detail
        await s.close()

        for exc, reason in ((RegexTimeout("over"), "timeout"),
                            (RegexUnavailable("its process ended"), "regex_unavailable")):
            inbox = Inbox()
            pool = LocalPool(fail=lambda text, pos, exc=exc:
                             exc if pos == 0 and len(text) >= 900 else None)
            s = Session(Link(), inbox, regex_pool=pool)
            with mock.patch.object(engine, "REGEX_OVERLAP", 100):
                task = asyncio.ensure_future(s.wait(Regex("never"), 1.0))
                await until(lambda: len(pool.calls) >= 1)
                inbox.feed(b"a" * 500)
                await until(lambda: len(pool.calls) >= 2)
                inbox.feed(b"b" * 500)
                await until(lambda: len(pool.calls) >= 3)
                try:
                    await task
                    raise AssertionError("found")
                except StepFailed as e:
                    assert e.reason == reason, (reason, e.reason, e.detail)
            looks = [(n, pos) for _p, n, pos in pool.calls]
            assert looks[1] == (500, 0) and looks[2][1] == engine.REGEX_CONTEXT, looks
            assert (1000, 0) in looks[3:], "the last look went over everything"
            await s.close()
    asyncio.run(main())
    print("waits: no time left looks once; the last look over everything: too slow is "
          "best effort (a timeout), a worker gone fails the step  OK")


def test_long_output():
    """A verify finds a text that came 100 KB before; what came before all that is kept is
    said to be left out, for a text and for a regular expression (the last 64 KB)."""
    async def main():
        async def fails(call, *said):
            try:
                await call
            except StepFailed as e:
                assert all(x in e.detail for x in said), (said, e.detail)
                return e.detail
            raise AssertionError("found")

        inbox, pool = Inbox(), LocalPool()
        s = Session(Link(), inbox, regex_pool=pool)
        inbox.feed(b"Booting from slot B\r\n")
        for _ in range(100):
            inbox.feed(b"x" * 1024)
        inbox.feed(b"login: ")
        await s.verify("Booting from slot B", 0)
        await s.verify(Regex("log[a-z]+"), 0)
        await fails(s.verify(Regex("slot [AB]"), 0), "only the last 64 KB")
        assert max(n for _p, n, _pos in pool.calls) <= engine.REGEX_KEEP + engine.REGEX_CONTEXT
        assert "looked through" not in await fails(s.verify("absent", 0), "was not in")
        for _ in range(300):
            inbox.feed(b"x" * 1024)
        await fails(s.verify("Booting from slot B", 0), "only the last 128 KB")
        await fails(s.wait("Booting from slot B", 0), "did not come", "only the last 128 KB")
        await s.close()
    asyncio.run(main())
    print("a long output: an early text is found, what is not kept is said  OK")


def test_braces():
    """Only {name} of a parameter and {{name}} mean something: other braces are sent as they
    are typed."""
    def sent(text, params=(), **values):
        seq = model.parse_sequence({"name": "s", "params": [{"name": p} for p in params],
                                    "steps": [{"type": "send", "text": text}]})
        return model.compile_sequence(seq, values, "utf-8")[0].texts[0]

    for text in ('{"cmd":{"led":1}}', "t={{1,2},{3,4}}", "a }} b {{"):
        cmd = model.parse_command({"name": "c", "text": text}).as_sequence()
        assert model.compile_sequence(cmd, {}, "utf-8")[0].texts == [text], text
        assert sent(text) == text, text
    assert sent('{"net":{"ip":"{ip}"}}', ["ip"], ip="10.0.0.5") == '{"net":{"ip":"10.0.0.5"}}'
    assert sent("{{ip}} {ip}", ["ip"], ip="x") == "{ip} x"
    # three braces: the value in braces, as in 3.12.0
    assert sent("set {{{ip}}} ${{{ip}}}", ["ip"], ip="x") == "set {x} ${x}"
    assert sent('{"a":{"b":{{{ip}}}}}', ["ip"], ip="1") == '{"a":{"b":{1}}}'
    assert sent("{{{{ip}}}}", ["ip"], ip="x") == "{{{ip}}}", "four: the text, in braces"
    assert model.substitute("{{{ip}}}", {"ip": "."}, quote=lambda v: "\\" + v) == "{\\.}"
    assert model.placeholders("{{{a}}} {{b}} {c}") == {"a", "c"}
    # what goes out otherwise than with 3.12.0
    for text in ('{{"led":1}}', r"\d{{2}}", '{"c":{"led":1}}', "{{{{ip}}}}", "a }}"):
        assert model.braces_changed(text), text
    for text in ("", "{ip}", "{{ip}}", "{{{ip}}}", '{"a":1}', r"\d{2}", '{"ip":{ip}}'):
        assert not model.braces_changed(text), text
    print("braces: nested JSON and Lua tables go out as typed, {{name}} is {name}, "
          "{{{name}}} the value in braces  OK")


def test_sequence_run():
    """A BREAK step, a two-line text step verified from its first line, a note; a run
    stopped while it waits ends "stopped" at that step, the rest skipped."""
    async def main():
        inbox = Inbox()
        link = Link(inbox, answer=lambda line: f"\r\n{line.upper()}-OUT\r\n=> ".encode())
        seq = model.parse_sequence({"name": "r", "steps": [
            {"type": "send", "key": "break", "note": "into the bootloader"},
            {"type": "send", "text": "a\nb"},
            {"type": "verify", "text": "A-OUT", "timeout_s": 2},
            {"type": "verify", "text": "B-OUT", "timeout_s": 2}]})
        s = Session(link, inbox, regex_pool=LocalPool())
        steps = []
        res = await engine.SequenceRun(s, model.compile_sequence(seq, {}), steps.append).run()
        assert res.state == "done", res.to_dict()
        assert link.breaks == 1 and bytes(link.sent) == b"a\rb\r" and steps == [0, 1, 2, 3]
        assert res.steps[0].to_dict()["note"] == "into the bootloader"
        assert res.bytes_sent == 4
        assert any(e[2] == "step 1: BREAK (into the bootloader)" for e in s.transcript.entries)

        inbox = Inbox()
        s = Session(Link(inbox), inbox, regex_pool=LocalPool())
        seq = model.parse_sequence({"name": "w", "steps": [
            {"type": "send", "text": "go"}, {"type": "wait", "text": "never", "timeout_s": 30},
            {"type": "delay", "seconds": 1}]})
        run = engine.SequenceRun(s, model.compile_sequence(seq, {}))
        task = asyncio.ensure_future(run.run())
        await until(lambda: run.result.steps[1].state == "running")
        t0 = time.monotonic()
        run.stop()
        res = await task
        assert time.monotonic() - t0 < 5
        assert (res.state, res.reason, res.step) == ("stopped", "stopped", 1), res.to_dict()
        assert [x.state for x in res.steps] == ["ok", "stopped", "skipped"]
        assert res.steps[1].detail == "stopped by a user"
        assert s.transcript.entries[-1][1:] == ("error", "stopped at step 2: stopped by a user")
    asyncio.run(main())
    print("sequence run: BREAK step, two lines verified from the first, a note; stopped "
          "while waiting (stopped at that step, the rest skipped)  OK")


def main() -> None:
    test_inbox()
    test_transcript()
    test_step_result()
    test_link_errors_and_race()
    test_error_patterns()
    test_error_with_the_prompt()
    test_transcript_times()
    test_wait_edges()
    test_long_output()
    test_braces()
    test_sequence_run()
    print("\nPASS: the console's step engine at its edges")


if __name__ == "__main__":
    main()
