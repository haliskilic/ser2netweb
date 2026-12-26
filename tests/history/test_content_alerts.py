"""Notifications on traffic content (issue #194): a mapping's content rules.

Checks:
  * matching (ser2netweb/contentrules.py): a text or regular expression split over several
    reads is found, once, as its line grows and again on a new line (CR or LF ends one);
    a line longer than LINE_MAX is searched in windows that never read more than LINE_MAX
    characters, a match anywhere in it is found, and ^ doesn't match where it was cut;
    the mapping's console encoding decodes the text; hex bytes are found split over reads,
    each occurrence once (no overlap), with an excerpt; a rule only sees its direction;
  * a regular expression whose search can take very long, a back reference, one that
    matches an empty text or doesn't compile is refused, the usual ones are not;
  * the config: rules are read and checked at edit time (validate_input: the type, the
    pattern, the sizes, at most 20) with clear messages, loading never refuses them (a
    note, or the rule is not used: a line in the mapping's log), and a mapping without
    rules is written without the key (config.json stays as it was);
  * the watcher (ser2netweb/contentwatch.py): a match is logged, notified (content_match:
    the rule's interval instead of repeat_s, the JSON payload) and handed to the recorders;
    the rule's interval holds the next ones back and the next report counts them; it
    follows a runner that replaced the old one, a change of the rules, a gap in the
    traffic; a regular expression that takes too long is switched off;
  * the notification payloads: generic JSON (mapping id and name, rule, direction, time,
    excerpt, node), Slack (escaped: no ping), Teams, Discord, Telegram and e-mail, delivered
    to a local webhook and SMTP server; the Settings event and its hint;
  * upgrade: every config fixture loads and saves as it was (no content_rules key added,
    content_match not ticked), and rules round-trip through config.json;
  * live and default: a change of the rules is live (config.json keeps the default), the
    watcher runs the live rules, save-default writes them, revert puts the default back;
  * REST and the form: rules through POST / PATCH (refused with a reason when they can't
    be used), the OpenAPI description, /info's feature, the mapping form's section and its
    save.

Run: python3 tests/history/test_content_alerts.py
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import email
import email.policy
import glob
import json
import os
import re
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import HTTPServer
from types import SimpleNamespace

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT, Browser, Server, free_port
from tests.ops.test_notifications import MAILS, RECEIVED, Hook, Smtp, serve

from ser2netweb import contentrules, contentwatch, contentworker, live, notify
from ser2netweb.config import (
    NOTIFY_DEFAULT_EVENTS, NOTIFY_EVENTS, AdminUI, AppConfig, ConfigError, ConfigStore,
    ContentRule, MappingConfig, NotificationSettings,
)
from ser2netweb.contentrules import (
    EXCERPT_CHARS, FROM_DEVICE, SAMPLES, TO_DEVICE, WINDOW, WINDOW_STEP, Found, HexMatcher, Lines,
)
from ser2netweb.contentwatch import ContentMatch, ContentRuleOff, ContentWatch
from ser2netweb.state import AppState
from ser2netweb.web import auth
from ser2netweb.web.api import openapi_spec

TR = json.load(open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8"))
PW = "content-alerts-pass-1"
TOKEN = "s2n_content-alerts-operator-token"
# the regular expressions' process of the matching tests (stopped by main)
WORKER = contentworker.RegexWorker(lambda msg: None)


class Feed:
    """One direction of traffic through Lines and one rule, as the watcher runs it: what
    each read finds, and what a quiet tick finds (idle: the line so far, once it stopped
    growing)."""

    def __init__(self, match: str, pattern: str, encoding: str = "") -> None:
        self.match, self.pattern = match, pattern
        self.lines = Lines()
        self.hex = HexMatcher(contentrules.parse_hex(pattern)) if match == "hex" else None
        self.decoder = contentrules.decoder(encoding) if encoding else None
        self.ts = 0
        self.touch = -1

    def _find(self, segs) -> Found:
        if not segs:
            return Found(0, [])
        if self.match == "text":
            return contentrules.find_text(segs, self.pattern, SAMPLES)
        res = WORKER.run(segs, [contentworker.Rule("r", self.pattern, self.touch)])[0]
        self.touch = res.touch
        return res.found

    def feed(self, data) -> Found:
        self.ts += 1
        if self.hex is not None:
            return self.hex.feed([(data, self.ts)], SAMPLES)
        text = self.decoder.decode(data) if self.decoder is not None else data
        return self._find(self.lines.feed([(contentrules.normalize(text), self.ts)]))

    def idle(self) -> Found:
        seg = self.lines.idle()   # (as once the line got no new traffic for IDLE_S)
        return self._find([seg] if seg else [])


def excerpts(found: Found) -> list[str]:
    return [excerpt for _ts, excerpt in found.samples]


# ------------------------------------------------------------------------------ matching
def test_split_reads():
    for kind in ("text", "regex"):
        f = Feed(kind, "ALARM")
        assert [f.feed(p).total for p in ("temp 41 AL", "AR", "M 3")] == [0, 0, 0], \
            "searched while the line arrives"
        assert excerpts(f.idle()) == ["temp 41 ALARM 3"], "a line that stopped growing"
        assert f.feed(" still the same line").total == 0 and f.idle().total == 0, \
            "a match is reported once"
        found = f.feed("\r\nALARM again\nok\rALARM")
        assert found.total == 1 and excerpts(found) == ["ALARM again"], (kind, found)
        assert excerpts(f.idle()) == ["ALARM"], kind
    r = Feed("regex", r"^TEMP=(\d+)C$")
    assert r.feed("xTEMP=1C\nTEM").total == 0, "^ is the line's start"
    assert excerpts(r.feed("P=99C\r\n")) == ["TEMP=99C"]
    # the console encoding decodes the text (a decoder per direction, split characters too)
    t = Feed("text", "SICAKLIK YÜKSEK", "cp857")
    data = "SICAKLIK YÜKSEK\n".encode("cp857")
    assert t.feed(data[:11]).total == 0 and excerpts(t.feed(data[11:])) == ["SICAKLIK YÜKSEK"]
    u = Feed("text", "çalışma", "utf-8")
    raw = "durum: çalışma\n".encode()
    assert sum(u.feed(raw[i:i + 1]).total for i in range(len(raw))) == 1   # one byte a read
    # an excerpt: printable, at most EXCERPT_CHARS of the line around the match
    ex = excerpts(Feed("text", "ALARM").feed("x" * 500 + "\x1bALARM" + "y" * 500 + "\n"))[0]
    assert ex.startswith("…") and ex.endswith("…") and "\\x1bALARM" in ex and "\x1b" not in ex
    assert len(ex) <= EXCERPT_CHARS + 2, len(ex)
    # ... also where escapes make the printable text longer than the line (L4)
    for filler in ("​" * 1000, "\x1b" * 1000, "\x00" * 50):
        ex = contentrules.text_excerpt(filler + "ALARM" + filler, len(filler), len(filler) + 5)
        assert len(ex) <= EXCERPT_CHARS + 2 and "ALARM" in ex, (len(ex), ex[:60])
    assert len(contentrules.hex_excerpt(bytes(64) * 2, 0, 64)) <= EXCERPT_CHARS
    print("text and regex: split over reads, a line searched once complete or once it stopped "
          "growing, each match once, ^ and $ per line, the console encoding, printable "
          "excerpts of at most 200 characters (escapes too)  OK")


def test_boundaries():
    """M2: a line is searched when it is complete, never while it arrives: read boundaries
    make no false match, no cut-off capture and no split count; a prompt is found once it
    stopped growing."""
    cases = [("OK$", ["status OK", ", but degraded\n"], []),
             ("ERR(?!OR)", ["ERR", "OR: none\n"], []),
             (r"\bFAIL\b", ["FAIL", "OVER complete\n"], []),
             (r"TEMP=(\d+)", ["TEMP=1", "23\n"], ["TEMP=123"]),
             (r"\d{3,}", ["error 12", "34\n"], ["error 1234"]),
             ("[0-9]+", ["12", "34\n"], ["1234"])]
    for pattern, parts, want in cases:
        f = Feed("regex", pattern)
        got: list[str] = []
        for part in parts:
            got += excerpts(f.feed(part))
        assert got == want, (pattern, got)
        assert f.idle().total == 0, pattern
    f = Feed("text", "ALARM")
    assert f.feed("ALARM").total == 0
    assert excerpts(f.feed(": pump 3 overheated\n")) == ["ALARM: pump 3 overheated"], \
        "the excerpt is the whole line"
    p = Feed("regex", "login: $")
    assert p.feed("\r\nubuntu login: ").total == 0
    assert excerpts(p.idle()) == ["ubuntu login: "], "a prompt: found once it stopped growing"
    assert p.feed("admin\n").total == 0, "and not again when the line ends"
    # one occurrence counts once, wherever the reads cut it
    for kind, pattern in (("text", "ALARM 7"), ("regex", r"ALARM \d+")):
        f = Feed(kind, pattern)
        total = sum(f.feed(ch).total for ch in "x ALARM 7 y\nALARM 7\n")
        assert total == 2, (kind, total)
    # N3: a device's line that pauses (a slow sensor) is searched at the pause; a match that
    # reached the pause is counted then and not again when the line goes on
    for pattern, parts, want in ((r"ERROR.*", ["ERROR: ti", "meout\n"], 1),
                                 (r"TEMP=(\d+)", ["TEMP=12", "3 C\n"], 1),
                                 (r"\d+", ["T 12", "3 C 4\n"], 2),
                                 (r"reboot( \d+)?", ["reboot", " 5\n"], 1)):
        f = Feed("regex", pattern)
        total = f.feed(parts[0]).total + f.idle().total + f.feed(parts[1]).total
        assert total == want, (pattern, total)
    # L9: a greedy match that reached a pause in a line longer than a window, counted once
    line = ("x" * 51 + "ERROR") * 80
    one = Feed("regex", r"ERROR.*")
    whole = one.feed(line + "\n").total
    paused = Feed("regex", r"ERROR.*")
    total = paused.feed(line[:4000]).total + paused.idle().total
    total += paused.feed(line[4000:] + "\n").total
    assert total == whole, (total, whole)
    # ... a look at the pause only once the line got no new traffic for IDLE_S, on the
    # monotonic clock (L1: the reads' time.time_ns may step); what is sent to a device after
    # TX_IDLE_S (L5: past a pause in typing, but a command sent without a line end is found)
    lines = Lines()
    lines.feed([("reboot", 10 ** 18, 1_000_000_000)])
    assert lines.idle(1_000_000_000 + int(contentrules.IDLE_S * 1e9) - 1) is None
    assert lines.idle(1_000_000_000 + int(contentrules.IDLE_S * 1e9)) is not None
    typed = Lines(idle_s=contentrules.TX_IDLE_S)
    typed.feed([("REBOOT", 1, 1)])
    assert typed.idle(1 + int(contentrules.IDLE_S * 1e9) * 2) is None
    assert typed.idle(1 + int(contentrules.TX_IDLE_S * 1e9)) is not None
    never = Lines(idle_s=None)
    never.feed([("reboot", 1)])
    assert never.idle(10 ** 15) is None and never.idle() is not None, "(a gap: searched)"
    print("line boundaries: OK$, ERR(?!OR), \\bFAIL\\b no false match; TEMP=(\\d+) and \\d{3,} "
          "whole; one occurrence counts once (a greedy match at a pause too); a prompt found "
          f"once it got no new traffic for {contentrules.IDLE_S:g} s (monotonic), what is sent "
          f"to a device after {contentrules.TX_IDLE_S:g} s  OK")


class SpyRegex:
    """A compiled expression that remembers how long the texts searched were."""

    def __init__(self, pattern: str) -> None:
        self.regex = re.compile(pattern, re.MULTILINE)
        self.lengths: list[int] = []

    def finditer(self, subject: str, pos: int = 0):
        self.lengths.append(len(subject))
        return self.regex.finditer(subject, pos)


class Quiet:
    def tick(self) -> None:
        pass


def search(spy, segs) -> contentworker._Search:
    """The worker's search of segments, in this process (no time limit)."""
    s = contentworker._Search(spy, spy.regex.pattern, SAMPLES, False, 10.0, Quiet())
    for i, seg in enumerate(segs):
        s.segment(i, [seg.text, seg.cut0, seg.cut1, seg.skip, seg.defer, seg.base, seg.start0],
                  contentworker._line_ranges(seg.text), False)
    return s


def test_line_cap():
    stream = "a" * 6000 + "NEEDLE-1" + "b" * 5000 + "NEEDLE-2" + "c" * 9000
    # a stream without line ends, 700 characters a read: searched in parts, each match once
    for kind, pattern in (("text", "NEEDLE-"), ("regex", r"NEEDLE-\d+")):
        f = Feed(kind, pattern)
        found: list[str] = []
        for i in range(0, len(stream), 700):
            found += excerpts(f.feed(stream[i:i + 700]))
            assert len(f.lines.pending) <= contentrules.LINE_MAX + 700, len(f.lines.pending)
        found += excerpts(f.idle())
        assert len(found) == 2 and "NEEDLE-1" in found[0] and "NEEDLE-2" in found[1], \
            (kind, found)
    # a regular expression reads at most WINDOW characters per search: long lines in windows
    # WINDOW_STEP apart, short lines together up to WINDOW
    spy = SpyRegex(r"NEEDLE-\d+")
    s = search(spy, Lines().feed([(stream + "\n" + "short line\n" * 2000, 1)]))
    assert s.count == 2 and max(spy.lengths) <= WINDOW + 2 * contentworker.CONTEXT + 2, \
        (s.count, max(spy.lengths))
    assert len(spy.lengths) <= len(stream) // WINDOW_STEP + 22000 // WINDOW + 4, len(spy.lengths)
    # a match across a window's edge (up to WINDOW - WINDOW_STEP characters) is found once
    for at in (WINDOW_STEP - 3, WINDOW - 4, WINDOW + WINDOW_STEP - 5):
        edge = "z" * at + "NEEDLE-77777" + "z" * 3000 + "\n"
        s = search(SpyRegex(r"NEEDLE-\d+"), Lines().feed([(edge, 1)]))
        assert s.count == 1 and "NEEDLE-77777" in s.samples[0][3], (at, s.count, s.samples)
    # ... and where a long line that is still arriving is cut into parts
    for at in range(contentrules.LINE_MAX - 1100, contentrules.LINE_MAX + 40, 7):
        f = Feed("regex", r"NEEDLE-\d+")
        line = "q" * at + "NEEDLE-123456" + "q" * 9000
        got = []
        for i in range(0, len(line), 1000):
            got += excerpts(f.feed(line[i:i + 1000]))
        got += excerpts(f.feed("\n"))
        assert len(got) == 1 and "NEEDLE-123456" in got[0], (at, got)
    # text and hex rules (in the server process) take time in proportion to the traffic:
    # four times the traffic, at most about four times the time, also with the worst input
    # for the search (a near miss at every position)
    for kind, pattern, unit in (("text", "a" * 255 + "b", "a" * 4000),
                                ("hex", "00 " * 63 + "01", b"\x00" * 4000)):
        took = []
        for times in (8, 32):
            f = Feed(kind, pattern)
            begun = time.perf_counter()
            for _ in range(times):
                f.feed(unit)
            took.append(time.perf_counter() - begun)
        assert took[1] < took[0] * 8 + 0.05, (kind, took)
    # N6: a look at a pause, then the line passes LINE_MAX: each occurrence once
    for kind, pattern in (("text", "ERROR"), ("regex", "ERROR")):
        f = Feed(kind, pattern)
        line = ("x" * 51 + "ERROR") * 80
        total = f.feed(line[:4000]).total + f.idle().total + f.feed(line[4000:4200]).total
        total += f.feed(line[4200:] + "\n").total
        assert total == 80, (kind, total)
    # N7: a window's search sees the line around it: \b and a lookbehind at a window's start,
    # and no lookahead into the next line
    for at, pattern, text, want in ((1022, r"\bERROR\b", "NOERROR ", 0),
                                    (1021, r"\bERROR\b", "N ERROR ", 1),
                                    (1021, r"(?<=id=)\d+", "id=4711 ", 1),
                                    (1022, r"(?<=id=)\d+", "id=4711 ", 1),
                                    (1023, r"(?<=id=)\d+", "id=4711 ", 1)):
        line = "q" * (at - 2) + "  " + text + "q" * 3000 + "\n"
        s = search(SpyRegex(pattern), Lines().feed([(line, 1)]))
        assert s.count == want, (at, pattern, s.count)
    s = search(SpyRegex(r"ERROR \d(?=\nFATAL)"), Lines().feed([("ERROR 1\nFATAL x\n", 1)]))
    assert s.count == 0, "a lookahead saw the next line"
    s = search(SpyRegex(r"(?<=FATAL\n)x"), Lines().feed([("FATAL\nx\n", 1)]))
    assert s.count == 0, "a lookbehind saw the line before"
    import sys as _sys
    for end in ("Z", "z") if _sys.version_info >= (3, 14) else ("Z",):   # (\z: Python 3.14)
        s = search(SpyRegex("FAIL\\" + end), Lines().feed([("FAIL\nok FAIL\n", 1)]))
        assert s.count == 2, f"\\{end} is a line's end"
    # L8: an expression with a lookaround: each line its own subject, one time limit for a
    # group of them (not a guarded search per line)
    spy = SpyRegex(r"ERROR(?= \d)")
    s = search(spy, Lines().feed([("ERROR 1 x\n" * 300, 1)]))
    assert s.count == 300 and len(spy.lengths) == 300, (s.count, len(spy.lengths))
    # L3: an earlier look's lines and windows are not searched again
    lines = Lines()
    lines.feed([("q" * 3000 + "NEEDLE-1 ", 1, 1)])
    first = lines.idle()
    rest = lines.feed([("NEEDLE-2\n", 2, 2)])
    spy = SpyRegex(r"NEEDLE-\d")
    a = search(spy, [first])
    looked = len(spy.lengths)
    spy.lengths.clear()
    b = search(spy, rest)
    assert (a.count, b.count) == (1, 1) and looked >= 5 and len(spy.lengths) <= 2, \
        (a.count, b.count, looked, spy.lengths)
    # where a long line was cut, ^ is no line start
    a = Feed("regex", "^START")
    assert a.feed("q" * (contentrules.LINE_MAX + 10)).total == 0
    assert a.feed("START").total == 0 and a.idle().total == 0, "^ matched where the line was cut"
    assert a.feed("\nSTART\n").total == 1
    print(f"long lines: searched in parts as they arrive, each match once (a pause first "
          f"too); a regex search reads at most {WINDOW} characters (windows {WINDOW_STEP} "
          "apart) and sees the line around them (\\b, lookbehind), never the next or the last "
          "line; a match across a window's edge or a part's is found; text and hex linear; ^ "
          "not where it was cut  OK")


def test_hex():
    h = Feed("hex", "02 FF 10")
    assert h.feed(b"\x00\x01\x02").total == 0
    found = h.feed(b"\xff\x10\x03")
    assert found.total == 1 and excerpts(found) == ["00 01 [02 FF 10] 03"], found
    assert h.feed(b"\x02\xff\x10\x02\xff\x10").total == 2
    aa = Feed("hex", "41 41")
    counts = [aa.feed(part).total for part in (b"AA", b"A", b"A", b"xAAA")]
    assert counts == [1, 0, 1, 1], f"each occurrence once, none overlapping: {counts}"
    for text, want in (("02 FF 10", b"\x02\xff\x10"), ("02:ff:10", b"\x02\xff\x10"),
                       ("0x02 0xFF,0x10", b"\x02\xff\x10"), ("02ff10", b"\x02\xff\x10"),
                       ("0x0201", b"\x02\x01")):
        assert contentrules.parse_hex(text) == want, text
    for bad in ("0g", "123", "0x", "02 F"):
        try:
            contentrules.parse_hex(bad)
        except ValueError:
            continue
        raise AssertionError(f"parsed {bad!r}")
    long = bytes(range(40)) + b"\xde\xad" + bytes(range(40))
    ex = excerpts(Feed("hex", "DE AD").feed(long))[0]
    assert ex.startswith("… 18 19") and "[DE AD] 00 01" in ex and ex.endswith("0F"), ex
    # each match has the time of the read it came in (L6)
    m = HexMatcher(b"\x01\x02")
    found = m.feed([(b"\x01", 100), (b"\x02 ", 200), (b"x\x01\x02", 300)], SAMPLES)
    assert [ts for ts, _e in found.samples] == [100, 300], found
    # a hex pattern's text is bounded too (L8)
    assert contentrules.pattern_problem("hex", "02 " * 200) == \
        "a hex pattern has at most 320 characters"
    print("hex: found split over reads, each occurrence once, \"02 FF 10\" / 02:ff:10 / 0x02 / "
          "02ff10, an excerpt with the bytes around it, each match's own time, the pattern's "
          "text bounded  OK")


def test_directions():
    assert contentrules.SIDES == {"from_device": (FROM_DEVICE,), "to_device": (TO_DEVICE,),
                                  "both": (FROM_DEVICE, TO_DEVICE)}
    # each direction has lines of its own: a pattern split between them is no match
    rx, tx = Lines(), Lines()
    segs = rx.feed([("BO", 1)]) + tx.feed([("OT\n", 2)]) + rx.feed([("x\n", 3)])
    assert contentrules.find_text(segs, "BOOT", SAMPLES).total == 0
    print("direction: from the device, to the device, both (each direction on its own)  OK")


def test_regex_problems():
    fine = [r"ALARM", r"Temp=(\d+)", r"^ALARM", r"error.*timeout", r"(?i)over ?heat",
            r"^(\w+): (\d+)$", r"(\d+)-(\d+)-(\d+)", r"ERROR|FAIL", r".*ERROR.*",
            r"ERROR: .* at line \d+ col \d+", r"(\d{1,3}\.){3}\d{1,3}", r"(?:foo|bar)+",
            r"(?i)temp(erature)?\s*[:=]\s*(-?\d+)", r"^(\S+) (\S+) (.*)$", r"[^,]*,[^,]*,X",
            r"\bERR\d{3}\b", r"(?=foo)\w+bar", r"Sıcaklık=(\d+)"]
    for p in fine:
        assert contentrules.regex_problem(p) is None, (p, contentrules.regex_problem(p))
        assert contentrules.regex_warning(p) is None, (p, contentrules.regex_warning(p))
    # refused: what can't be a rule at all
    refused = {r"a*": "empty text", r"^$": "empty text", r"(": "not a valid"}
    for p, why in refused.items():
        problem = contentrules.regex_problem(p)
        assert problem and why in problem, (p, problem)
    # the same verdicts as compiling and searching an empty text gives, without doing either
    # in this process (some expressions take minutes for it): what only the compiler refuses,
    # contradicting flags, empty matches behind groups, lookarounds and boundaries
    for p in (r"(?<=a+)b", r"(?a)(?u)x", r"(?<!ab|c)x", r"x{3,2}", r"[", r"(?P<a>x)(?P<a>y)",
              r"(a)?\1", r"(a?)\1", r"(a)?(?(1)b|)", r"()(?(1)|b)", r"\b", r"\B", r"(?=)",
              r"(?!a)", r"(?!)", r"(?<=)", r"(?:a|)b?", r"a{0}", r"\A\Z", r"(?i:a*)", r"(?=a)"):
        problem = contentrules.regex_problem(p)
        try:
            empty = re.compile(p).search("") is not None
        except (re.error, ValueError) as e:
            assert problem == f"not a valid regular expression: {e}", (p, problem)
        else:
            assert (problem is not None) == empty and (not empty or "empty text" in problem), \
                (p, problem)
    code = ("import sys, re; sys.path.insert(0, sys.argv[1])\n"
            "from ser2netweb.config import ContentRule, content_rule_problem\n"
            "def no(*a, **k): raise AssertionError('compiled in the server')\n"
            "re.compile = no\n"
            "print(content_rule_problem(ContentRule(match='regex', pattern=sys.argv[2])))")
    for p, want in ((r"(?:(?:(?:x?){9999}){9999}){9999}", "it matches an empty text"),
                    (r"(?:(?:(?:x?){9999}){9999}){9999}y", "None")):
        out = subprocess.run([sys.executable, "-c", code, ROOT, p], capture_output=True,
                             text=True, timeout=60)
        assert out.stdout.startswith(want), (p[:40], out.stdout, out.stderr[-300:])
    # warned about (the worker's time limit is the guard): the shapes that can take long
    warned = {r"(a+)+$": "repeat inside", r"(\w+\s)*x": "repeat inside",
              r".*a.*c": "same characters", r"\w+\d+x": "same characters",
              r"a.*b.*c.*d": "same characters", r"(.*)(.*)x": "same characters",
              r"(a|a)*b": "begin alike", r"(a?)*b": "can be empty",
              r"(x)\1": "back reference", r"(?P<a>x)(?P=a)": "back reference"}
    for p, why in warned.items():
        warning = contentrules.regex_warning(p)
        assert contentrules.regex_problem(p) is None and warning and why in warning, (p, warning)
    # what the allowed shapes cost on a line of LINE_MAX characters, measured
    for p, text in ((r".*ERROR.*", "x" * contentrules.LINE_MAX),
                    (r"ERROR: .* at line \d+ col \d+", "ERROR: " + "at line 1 " * 400),
                    (r"(\d+)-(\d+)-(\d+)x", "1-2-3" * 800)):
        begun = time.perf_counter()
        re.compile(p).search(text)
        assert time.perf_counter() - begun < 1.0, p
    print(f"regular expressions: {len(refused)} unusable ones refused, {len(warned)} costly "
          f"shapes warned about, {len(fine)} usual ones neither  OK")


def test_probe():
    """An edit runs each new pattern over test texts in a worker of its own, each a whole
    WINDOW as the traffic gives one (M4). N4: a pattern is refused only when one of its
    searches takes many times the limit (REFUSE_S), measured twice (the process warmed up
    first); one over the limit or near it is warned about, on this machine; only fast
    verdicts are kept (at most PROBED_MAX); only new or changed patterns are probed, so a
    rule already stored never holds up an edit. L10: texts made of the pattern's own
    characters ((b+)+$). L2: a test the process could not finish refuses, and keeps nothing.
    M2: one edit's test takes at most PROBE_S; a pattern not tested by then is refused."""
    prober = contentworker.Prober()
    pats = [r"(a+)+$", r"(b+)+$", r".*a.*b", r"^(\w+\s)*\w+$", r"TEMP=(\d+)", r"\w+=\d+",
            r"[0-9]+x"]
    assert max(len(t) for t in contentworker._probe_lines()) == WINDOW
    assert contentworker._pattern_lines(r"(b+)+$")[0] == "b" * 47 + "!"
    begun = time.monotonic()
    slow, untested = prober.slow(pats, budget=60.0)   # (two refusals take 2 s each)
    took = time.monotonic() - begun
    assert set(slow) == {r"(a+)+$", r"(b+)+$"} and not untested, (slow, untested)
    assert r"(a+)+$" not in contentrules.PROBED, "a slow verdict is not kept"
    assert contentrules.regex_warning(r"^(\w+\s)*\w+$"), "warned about, but not slow"
    # what the probe measured is kept for the edit's warning; \w+=\d+ and [0-9]+x take a
    # few ms a window (O(window²): 1024 characters, not 4096); .*a.*b (cubic) takes long,
    # how long depends on the machine and the Python: the warning says what it measured
    for p in (r"\w+=\d+", r"[0-9]+x", r"TEMP=(\d+)"):
        assert contentrules.PROBED[p] < contentrules.LIMIT_S / 2, (p, contentrules.PROBED[p])
    took_ab = contentrules.PROBED[r".*a.*b"]
    warned = mapping([{"match": "regex", "pattern": r".*a.*b"}]).input_warnings()
    expect = ("more than the 100 ms" if took_ab >= contentrules.LIMIT_S else
              "near the 100 ms" if took_ab > contentrules.LIMIT_S * contentrules.WARN_PART
              else "same characters")
    assert len(warned) == 1 and expect in warned[0], (took_ab, warned)
    contentrules.PROBED[r"Over (\d+)"] = 0.3
    over = mapping([{"match": "regex", "pattern": r"Over (\d+)"}]).input_warnings()
    assert over == ["Content rule 1: its search of a test text took 300 ms on this machine, "
                    "more than the 100 ms a search may take: traffic like it would switch the "
                    "rule off."], over
    begun = time.monotonic()
    assert prober.slow(pats[2:]) == ({}, []) and time.monotonic() - begun < 0.05, \
        "kept per pattern"
    m = mapping([{"match": "regex", "pattern": r"(a+)+$"},
                 {"name": "Words", "match": "regex", "pattern": r"^(\w+\s)*\w+$"},
                 {"match": "regex", "pattern": r"(a|a)*b", "enabled": False}])
    assert refused(m) == "", "the edit's own rules refuse none of them"
    warnings = m.input_warnings()
    assert len(warnings) == 2 and warnings[0].startswith("Content rule 1: a repeated group") \
        and warnings[1].startswith("Content rule 2 (Words): a repeated group") and \
        "the rule is switched off)." in warnings[1], warnings
    contentrules.PROBED[r"Near (\d+)"] = 0.06
    near = mapping([{"match": "regex", "pattern": r"Near (\d+)"}]).input_warnings()
    assert near == ["Content rule 1: its search of a test text took 60 ms, near the 100 ms a "
                    "search may take: on a slower or busier machine the rule may be switched "
                    "off."], near
    from ser2netweb.web.routes import ops
    try:
        asyncio.run(ops.check_content_rules(m))
    except ConfigError as e:
        assert str(e).startswith("Content rule 1: one search of a test text took longer than "
                                 "1 s on this machine (a search may take 100 ms)"), str(e)
    else:
        raise AssertionError("(a+)+$ taken")
    # the same rules stored already: nothing is probed, nothing refused (a rename, a baud
    # rate); a pattern changed or switched on is probed
    begun = time.monotonic()
    asyncio.run(ops.check_content_rules(m, copy.deepcopy(m)))
    assert time.monotonic() - begun < 0.5, "a stored rule was probed"
    stored = copy.deepcopy(m)
    stored.options.content_rules[0].enabled = False
    try:
        asyncio.run(ops.check_content_rules(m, stored))
    except ConfigError:
        pass
    else:
        raise AssertionError("a rule switched on was not probed")
    del m.options.content_rules[0]
    asyncio.run(ops.check_content_rules(m))   # (the disabled (a|a)*b is not tried)
    # M2: one edit's test is bounded; what it could not get to is refused, and not kept
    # (patterns slow on any machine: each one's second measurement at REFUSE_S runs past the
    # 0.8 s cap)
    many = [r"(a+)+$", r"(a+)+$ ", r"(a+)+$  "]
    budget = contentworker.PROBE_S
    contentworker.PROBE_S = 0.8
    try:
        begun = time.monotonic()
        slow, untested = prober.slow(many)
        capped = time.monotonic() - begun
        if TIMER:
            assert not slow and untested and capped < 0.8 + 1.8, (slow, untested, capped)
        else:   # (no CPU timer: the first one stalls twice, 2 x kill_s, and is refused)
            assert list(slow) == many[:1] and untested == many[1:] and \
                capped < 0.8 + 4 * contentworker.REFUSE_S + 2, (slow, untested, capped)
        assert not any(p in contentrules.PROBED for p in many)
        try:
            asyncio.run(ops.check_content_rules(mapping(
                [{"match": "regex", "pattern": p} for p in many])))
        except ConfigError as e:
            assert ("its regular expression could not be tested within 0.8 s" if TIMER else
                    "on this machine") in str(e), str(e)
        else:
            raise AssertionError("an untested pattern was taken")
    finally:
        contentworker.PROBE_S = budget
    # L2: a test the process can't finish (held up twice): refused, nothing kept
    with worker_module():
        held = contentworker.Prober("s2n_test_workers:hang")
        held.kill_s = 0.3
        slow, untested = held.slow([r"HELD (\d+)"])
        assert list(slow) == [r"HELD (\d+)"] and "its test did not finish" in slow[r"HELD (\d+)"] \
            and r"HELD (\d+)" not in contentrules.PROBED, (slow, untested)
    # N11: the kept verdicts are bounded
    most = contentrules.PROBED_MAX
    contentrules.PROBED_MAX = 3
    try:
        prober.slow([f"Q{i}+X" for i in range(6)])
        assert len(contentrules.PROBED) <= 3 and "Q5+X" in contentrules.PROBED, \
            contentrules.PROBED
    finally:
        contentrules.PROBED_MAX = most
    print(f"edit-time probe ({WINDOW}-character windows and the pattern's own characters): "
          f"(a+)+$ and (b+)+$ refused ({took:.1f} s for seven patterns), .*a.*b warned about "
          f"({took_ab * 1000:.0f} ms here), \\w+=\\d+ and [0-9]+x fast; only new or changed "
          "patterns "
          f"probed; one edit's test capped ({capped:.1f} s with a 0.8 s cap, the rest refused); "
          "a held-up test refuses; only fast verdicts kept, at most PROBED_MAX  OK")


# ------------------------------------------------------------------------------ config
BASE = {"name": "line", "serial": {"port": "/dev/s2n-content-1"},
        # fixed port: never listened on (the tests' runners are stand-ins)
        "network": {"bind_ip": "127.0.0.1", "port": 4801}}


def mapping(rules, **extra) -> MappingConfig:
    return MappingConfig.from_dict({**copy.deepcopy(BASE), **extra,
                                    "options": {"content_rules": rules}})


def refused(m: MappingConfig) -> str:
    try:
        m.validate()
        m.validate_input()
    except ConfigError as e:
        return str(e)
    return ""


def test_config():
    m = mapping([{"name": "Overheat", "match": "regex", "pattern": r"TEMP=(\d+) ALARM",
                  "direction": "both", "min_interval_s": "30"}])
    r = m.options.content_rules[0]
    assert (r.name, r.match, r.direction, r.min_interval_s, r.enabled) == (
        "Overheat", "regex", "both", 30, True), r
    assert refused(m) == ""
    assert m.to_dict()["options"]["content_rules"][0]["pattern"] == r"TEMP=(\d+) ALARM"
    assert "content_rules" not in MappingConfig.from_dict(BASE).to_dict()["options"], \
        "a mapping without rules is written without the key"
    assert ContentRule().min_interval_s == 60 and ContentRule().enabled is True
    # disabled_reason: kept while the rule is off, gone once it is on (a client that
    # switches it on needs not clear it), bounded
    rules = mapping([{"pattern": "a", "enabled": False, "disabled_reason": "too slow"},
                     {"pattern": "b", "enabled": True, "disabled_reason": "stale"}]
                    ).options.content_rules
    assert [r.disabled_reason for r in rules] == ["too slow", ""], rules
    assert refused(mapping([{"pattern": "a", "enabled": False,
                             "disabled_reason": "x" * 301}])).startswith(
        "Content rule 1: disabled_reason is text of at most 300 characters.")
    cases = [
        ("x", 'options.content_rules: "x" is not a JSON list.'),
        ([1], "options.content_rules[0]: 1 is not a JSON object."),
        ([{}], "Content rule 1: it needs a pattern."),
        ([{"name": "Boot", "pattern": "a", "match": "glob"}],
         "Content rule 1 (Boot): the match type must be one of text, regex, hex."),
        ([{"pattern": "a", "direction": "up"}],
         "Content rule 1: the direction must be one of from_device, to_device, both."),
        ([{"pattern": "a", "min_interval_s": 0}],
         "Content rule 1: the time between notifications must be 1 to 86400 seconds."),
        ([{"pattern": "a", "min_interval_s": "soon"}],
         'options.content_rules[0].min_interval_s: "soon" is not a whole number.'),
        ([{"pattern": "a", "enabled": "maybe"}],
         'options.content_rules[0].enabled: "maybe" is not true or false.'),
        ([{"pattern": "zz", "match": "hex"}],
         "Content rule 1: 'zz' is not hex bytes (such as 02 FF 10)."),
        ([{"pattern": "00 " * 65, "match": "hex"}],
         "Content rule 1: a hex pattern has at most 64 bytes."),
        ([{"pattern": "a" * 257}], "Content rule 1: a pattern has at most 256 characters."),
        ([{"pattern": "a\nb"}],
         "Content rule 1: a pattern can't hold a line break or NUL: lines are matched one "
         "by one."),
        ([{"pattern": "x", "name": "n" * 65}],
         f"Content rule 1 ({'n' * 39}…): the name is text of at most 64 characters, without "
         "control characters."),
        ([{"pattern": "a"}] * 21, "A mapping has at most 20 content rules."),
    ]
    for value, want in cases:
        got = refused(mapping(value))
        assert got.startswith(want), (value, got)
    # loading never refuses them: config.json with rules an edit would refuse still loads,
    # validates and saves (a note where the type is wrong)
    cfg = AppConfig.from_dict({"mappings": [{**BASE, "options": {"content_rules": [
        {"pattern": "(a+)+", "match": "regex"}, "not a rule", {"pattern": "ok"}]}}]})
    cfg.validate()
    assert len(cfg.mappings[0].options.content_rules) == 2
    assert any("content_rules[1]" in n for n in cfg.load_notes), cfg.load_notes
    # Turkish messages
    from ser2netweb import i18n
    tok = i18n.set_language("tr")
    try:
        got = refused(mapping([{"pattern": "a", "direction": "up"}]))
    finally:
        i18n.reset(tok)
    assert got == TR["Content rule {0}: {1}."].format(
        1, TR["the direction must be one of {0}"].format("from_device, to_device, both")), got
    print("config: rules read and checked at edit time with a reason (types, pattern, sizes, "
          "at most 20; Turkish too), loading never refuses them, no key without rules  OK")


# ------------------------------------------------------------------------------ the watcher
class Runner:
    def __init__(self) -> None:
        self.monitors: set = set()

    def add_traffic_monitor(self, mon) -> None:
        self.monitors.add(mon)

    def discard_traffic_monitor(self, mon) -> None:
        self.monitors.discard(mon)

    def send(self, direction: int, data: bytes) -> None:   # (as the runner, in the loop)
        for mon in list(self.monitors):
            mon.feed_traffic(direction, data)

    def stop(self) -> None:
        for mon in list(self.monitors):
            mon.close()
        self.monitors.clear()


class Notifier:
    def __init__(self) -> None:
        self.emitted: list[tuple] = []

    def emit(self, event, key, mapping, detail="", **kwargs) -> bool:
        self.emitted.append((event, key, mapping, detail, kwargs))
        return True


class FakeState:
    def __init__(self, mappings: list[MappingConfig]) -> None:
        self.config = AppConfig.from_dict({})
        self.config.mappings = mappings
        self.config.admin_ui.node_name = "bench-7"
        self.runners: dict[str, Runner] = {m.id: Runner() for m in mappings}
        self.supervisor = SimpleNamespace(get_runner=lambda mid: self.runners.get(mid))
        self.notifier = Notifier()
        self.logs: list[str] = []

    def log(self, msg: str) -> None:
        self.logs.append(msg)

    def make_mapping_logger(self, m):
        return lambda msg: self.logs.append(f"[{m.name}] {msg}")


async def until(cond, seconds: float = 5.0) -> bool:
    for _ in range(int(seconds / 0.02)):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


async def watcher_checks():
    m = mapping([{"name": "Alarm", "match": "regex", "pattern": r"ALARM (\d+)",
                  "direction": "from_device", "min_interval_s": 60},
                 {"match": "hex", "pattern": "1B 5B", "direction": "to_device",
                  "min_interval_s": 1},
                 {"name": "off", "pattern": "ALARM", "enabled": False},
                 {"name": "broken", "match": "regex", "pattern": "("}], id="cw0000000001")
    st = FakeState([m])
    now = [1000.0]
    cw = ContentWatch(st, clock=lambda: now[0])
    seen: list = []                      # the recorders: every match
    reported: list[ContentMatch] = []    # the notifications: once per the rule's interval
    report = cw.report
    cw.report = lambda match, token=None, logged=False: (   # type: ignore[method-assign]
        reported.append(match), report(match, token, logged))
    remove = cw.add_recorder(seen.append)
    cw.add_recorder(lambda match: 1 / 0)
    await cw.start()
    try:
        runner = st.runners[m.id]
        assert len(runner.monitors) == 1, "a monitor on the mapping's runner"
        assert any("content rule 4 (broken) is not used: not a valid regular expression" in ln
                   for ln in st.logs), st.logs
        sent_at = time.time_ns()
        runner.send(FROM_DEVICE, b"boot ok\r\nALARM ")
        runner.send(FROM_DEVICE, b"17 high\r\n")
        assert await until(lambda: reported), "no report"
        first = reported[0]
        assert (first.mapping_id, first.mapping, first.rule_index, first.rule, first.match,
                first.direction, first.excerpt, first.excerpt_format, first.more_matches,
                first.node) == (m.id, "line", 0, "Alarm", "regex", "from_device",
                                "ALARM 17 high", "text", 0, "bench-7"), first
        assert sent_at <= first.time_ns <= time.time_ns(), "the time of the read"
        assert await until(lambda: seen) and seen == [first], (seen, first)
        event, key, name, detail, kw = st.notifier.emitted[0]
        assert (event, name, kw["repeat_s"]) == ("content_match", "line", 0), st.notifier.emitted
        assert detail.startswith("rule 'Alarm' (regex) matched what the device sent at ") and \
            detail.endswith(":\nALARM 17 high"), detail
        payload = kw["extra"]
        assert payload["mapping_id"] == m.id and payload["rule"] == "Alarm" and \
            payload["direction"] == "from_device" and payload["excerpt"] == "ALARM 17 high" \
            and payload["more_matches"] == 0 and payload["rule_index"] == 0 and \
            payload["excerpt_format"] == "text" and payload["pattern"] == r"ALARM (\d+)", payload
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}([+-]\d\d:\d\d|Z)?",
                            payload["matched_at"]), payload["matched_at"]
        assert any("[line] content rule 'Alarm' matched what the device sent: ALARM 17 high"
                   == ln for ln in st.logs), st.logs
        assert any("a recorder failed: ZeroDivisionError" in ln for ln in st.logs), st.logs
        # the rule's interval: the next matches are recorded each, held back from the
        # notifications and counted in the next one
        runner.send(FROM_DEVICE, b"ALARM 18\nALARM 19\nALARM 20\n")
        assert await until(lambda: len(seen) == 4), seen
        await asyncio.sleep(0.3)
        assert len(reported) == 1, "held back by the rule's interval"
        assert [s.excerpt for s in seen[1:]] == ["ALARM 18", "ALARM 19", "ALARM 20"], seen
        now[0] += 61
        runner.send(FROM_DEVICE, b"ALARM 21\n")
        assert await until(lambda: len(reported) == 2)
        assert reported[1].more_matches == 3 and reported[1].excerpt == "ALARM 21", reported[1]
        assert "\n(3 more matches since the last notification)" in reported[1].detail()
        # the other direction: the hex rule (its own interval, 1 s); disabled rules are not run
        runner.send(TO_DEVICE, b"\x1b[2J ALARM 99\n")
        assert await until(lambda: len(reported) == 3)
        assert (reported[2].rule, reported[2].match, reported[2].direction,
                reported[2].excerpt, reported[2].excerpt_format) == (
            "1B 5B", "hex", "to_device", "[1B 5B] 32 4A 20 41 4C 41 52 4D 20 39 39 0A", "hex"), \
            reported[2]
        # a new runner (the mapping restarted): the monitor follows it
        runner.stop()
        st.runners[m.id] = new = Runner()
        cw.check()
        assert len(new.monitors) == 1 and not runner.monitors
        now[0] += 61
        new.send(FROM_DEVICE, b"ALARM 5\n")
        assert await until(lambda: len(reported) == 4) and reported[3].excerpt == "ALARM 5"
        # a change of the rules (live config): applies at the next check; a disabled
        # mapping is not watched
        m.options.content_rules = [ContentRule(name="Fault", pattern="FAULT",
                                               min_interval_s=1)]
        cw.check()
        new.send(FROM_DEVICE, b"ALARM 6\nFAULT 1\n")
        assert await until(lambda: len(reported) == 5) and reported[4].rule == "Fault", reported
        m.enabled = False
        cw.check()
        assert not new.monitors, "a disabled mapping is not watched"
        m.enabled = True
        cw.check()
        assert len(new.monitors) == 1
        remove()
        before = len(seen)
        now[0] += 2
        new.send(FROM_DEVICE, b"FAULT 2\n")
        assert await until(lambda: len(st.notifier.emitted) == 6)
        assert len(seen) == before, "a recorder taken off gets nothing"
        assert cw.reported == 6
    finally:
        await cw.stop()
    assert not st.runners[m.id].monitors, "stop() takes the monitors off"
    print("watcher: a match is logged, notified (content_match, interval 0 at the Notifier, "
          "the payload) and recorded; the rule's interval holds the next notifications and "
          "the next one counts them; a new runner, a change of the rules, a disabled mapping, "
          "an unusable rule (logged), a recorder that fails or is taken off  OK")


async def watcher_history():
    """M6 / N11: the recorders (the traffic history) get each match with its own time and
    excerpt, at most HISTORY_MAX per rule per HISTORY_WINDOW_S of traffic time, and a
    ContentSuppressed record with how many more there were once that window closed (with no
    new match needed); notifications still go once per the rule's interval."""
    m = mapping([{"name": "Err", "pattern": "ERR", "min_interval_s": 3600}], id="cw0000000004")
    st = FakeState([m])
    clock, mono = [10 ** 18], [10 ** 12]
    wall, monotonic = contentwatch.wall_ns, contentwatch.mono_ns

    def tick(ns: int) -> None:
        clock[0] += ns
        mono[0] += ns
    contentwatch.wall_ns, contentwatch.mono_ns = (lambda: clock[0]), (lambda: mono[0])
    cw = ContentWatch(st)
    seen: list = []
    cw.add_recorder(seen.append)
    await cw.start()
    try:
        runner = st.runners[m.id]
        for i in range(25):
            tick(1000)
            runner.send(FROM_DEVICE, f"ERR {i}\n".encode())
        assert await until(lambda: len(seen) == contentwatch.HISTORY_MAX), seen
        await asyncio.sleep(0.3)
        assert [s.excerpt for s in seen] == [f"ERR {i}" for i in range(10)], seen
        times = [s.time_ns for s in seen]
        assert times == sorted(times) and len(set(times)) == 10, "each its read's time"
        tick(int(contentwatch.HISTORY_WINDOW_S * 1e9))   # (the window closes)
        assert await until(lambda: len(seen) == 11, 3), seen
        off = seen[-1]
        assert isinstance(off, contentwatch.ContentSuppressed) and off.suppressed == 15 and \
            off.rule == "Err" and off.until_ns - off.since_ns == \
            int(contentwatch.HISTORY_WINDOW_S * 1e9), off
        runner.send(FROM_DEVICE, b"ERR last\n")
        assert await until(lambda: len(seen) == 12), seen
        assert seen[-1].excerpt == "ERR last", seen[-1]
        notified = [e for e in st.notifier.emitted if e[0] == "content_match"]
        assert len(notified) == 1 and ":\nERR 0\n" in notified[0][3], notified
        # L1: the system clock steps back an hour: the windows follow the monotonic clock
        clock[0] -= 3600 * 10 ** 9
        tick(int(contentwatch.HISTORY_WINDOW_S * 1e9))
        n = len(seen)
        for i in range(3):
            tick(1000)
            runner.send(FROM_DEVICE, f"ERR after {i}\n".encode())
        assert await until(lambda: len(seen) == n + 3), seen[n:]
        assert [s.excerpt for s in seen[n:]] == [f"ERR after {i}" for i in range(3)]
    finally:
        contentwatch.wall_ns, contentwatch.mono_ns = wall, monotonic
        await cw.stop()
    # the time of each match is that of its read, not the batch's
    lines = Lines()
    segs = lines.feed([("ERR 1\nok\n", 100), ("ERR 2\n", 200), ("x ERR", 300)])
    segs.append(lines.idle())
    assert [ts for ts, _e in contentrules.find_text(segs, "ERR", SAMPLES).samples] == \
        [100, 200, 300]
    print("history hook: each match with its own time and excerpt, at most "
          f"{contentwatch.HISTORY_MAX} per rule per {contentwatch.HISTORY_WINDOW_S:g} s of "
          "traffic time, then a record of how many more once the window closed; one "
          "notification per the rule's interval  OK")


async def watcher_batches():
    """L2 and L3: two rules alike (a rebuild keeps them apart, each counts once); after a
    gap in the traffic both directions start afresh."""
    m = mapping([{"name": "to ops", "match": "hex", "pattern": "41", "direction": "to_device",
                  "min_interval_s": 1},
                 {"name": "to lab", "match": "hex", "pattern": "41", "direction": "to_device",
                  "min_interval_s": 1},
                 {"name": "alarm", "match": "regex", "pattern": "ALARM 1", "direction": "both",
                  "min_interval_s": 1},
                 {"name": "text", "pattern": "ALARM 1", "direction": "both",
                  "min_interval_s": 1},
                 {"name": "panic", "pattern": "PANIC", "direction": "both",
                  "min_interval_s": 1}], id="cw0000000005")
    st = FakeState([m])
    now = [10.0]
    cw = ContentWatch(st, clock=lambda: now[0])
    seen: list = []
    cw.add_recorder(seen.append)
    cw.loop = asyncio.get_running_loop()   # (no thread: _scan is called here)
    sig = ("utf-8", tuple((i, r.name, r.match, r.pattern, r.direction, r.min_interval_s)
                          for i, r in enumerate(m.options.content_rules)))
    rules = list(enumerate(m.options.content_rules))
    w = cw._build(m, rules, sig, None)
    cw._watched[m.id] = w
    gap = contentwatch._GAP

    async def scan(items) -> list:
        n = len(seen)
        w.tap._items = list(items)
        await asyncio.to_thread(cw._scan, w)
        for jobs in list(cw._jobs.values()):   # (what the regex thread does)
            while jobs:
                job, side, segs, _size = jobs.popleft()
                await asyncio.to_thread(cw._regex_job, job, side, segs)
        await asyncio.sleep(0.05)
        return seen[n:]
    try:
        got = await scan([(1, TO_DEVICE, b"xAx")])
        assert sorted(s.rule for s in got) == ["to lab", "to ops"], got
        w = cw._build(m, rules + [(5, ContentRule(name="q", pattern="Q"))], sig + ("x",), w)
        cw._watched[m.id] = w
        now[0] += 2
        got = await scan([(2, TO_DEVICE, b"A"), (3, TO_DEVICE, b"xAB")])
        for name in ("to ops", "to lab"):   # (each its own matcher: no text twice)
            assert [s.excerpt for s in got if s.rule == name] == [
                "78 41 78 [41] 78 41 42", "78 41 78 41 78 [41] 42"], (name, got)
        # a gap: neither direction matches across it (text and regex), without one both do
        now[0] += 2
        got = await scan([(4, TO_DEVICE, b"ALA"), (4, FROM_DEVICE, b"ALA"), (0, gap, b""),
                          (5, TO_DEVICE, b"RM 1\n"), (5, FROM_DEVICE, b"RM 1\n")])
        assert [s for s in got if s.rule in ("alarm", "text")] == [], got
        got = await scan([(6, TO_DEVICE, b"ALA"), (6, FROM_DEVICE, b"ALA"),
                          (7, TO_DEVICE, b"RM 1\n"), (7, FROM_DEVICE, b"RM 1\n")])
        assert sorted((s.rule, s.direction) for s in got if s.rule in ("alarm", "text")) == [
            ("alarm", "from_device"), ("alarm", "to_device"), ("text", "from_device"),
            ("text", "to_device")], got
        # N9 / L5: at a gap the lines in progress are searched first, both directions (a
        # command sent without a line end, by MQTT or a poll string, is not lost)
        now[0] += 2
        got = await scan([(8, FROM_DEVICE, b"PANIC: watchdog"), (8, TO_DEVICE, b"PANIC x"),
                          (0, gap, b"")])
        assert sorted((s.rule, s.direction, s.excerpt) for s in got if s.rule == "panic") == [
            ("panic", "from_device", "PANIC: watchdog"), ("panic", "to_device", "PANIC x")], got
        # L4: pieces queued for the regular expressions use the rules the mapping has when
        # they are searched: none once the mapping is gone, the new ones after a change
        now[0] += 2
        n = len(seen)
        w.tap._items = [(9, FROM_DEVICE, b"ALARM 1\n")]
        await asyncio.to_thread(cw._scan, w)
        cw._watched.pop(m.id, None)
        for jobs in list(cw._jobs.values()):
            while jobs:
                job, side, segs, _size = jobs.popleft()
                await asyncio.to_thread(cw._regex_job, job, side, segs)
        await asyncio.sleep(0.05)
        assert [s.rule for s in seen[n:] if s.rule == "alarm"] == [], seen[n:]
    finally:
        cw.worker.stop()
    print("two rules alike: kept apart by a rebuild, each counts once; after a gap neither "
          "direction matches across it, a device's line in progress searched before it  OK")


class LoopLag:
    """The longest the event loop took to run a 20 ms sleep's wake-up late (a blocked loop
    shows here)."""

    def __init__(self) -> None:
        self.worst = 0.0
        self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        while True:
            begun = time.monotonic()
            await asyncio.sleep(0.02)
            self.worst = max(self.worst, time.monotonic() - begun - 0.02)

    def stop(self) -> float:
        self._task.cancel()
        return self.worst


CATASTROPHIC = b"a" * 40 + b"b\n"   # (a+)+$ tries every way of splitting the run of a's
# where a CPU timer can stop a search (POSIX) it stops at 100 ms; elsewhere the process is
# ended after kill_s, twice
TIMER = hasattr(signal, "setitimer")
SLOW = "one search of a line took" if TIMER else "one search of a line gave no answer within"


def strikes(cw: ContentWatch, mapping_id: str, index: int) -> int:
    w = cw._watched.get(mapping_id)
    rule = next((r for r in w.rules if r.index == index), None) if w is not None else None
    return len(rule.strikes) if rule is not None else -1


async def watcher_limits():
    # (a+)+$ is refused by an edit; one stored in config.json runs all the same, in the
    # worker process, under its time limit
    m = mapping([{"name": "slow", "match": "regex", "pattern": "(a+)+$", "min_interval_s": 1},
                 {"name": "alarm", "match": "regex", "pattern": r"ALARM (\d+)",
                  "min_interval_s": 1},
                 {"name": "fast", "pattern": "OK", "min_interval_s": 1}], id="cw0000000002")
    assert refused(m) == "" and any("a repeated group" in w for w in m.input_warnings()), \
        "an edit warns about it"
    st = FakeState([m])
    cw = ContentWatch(st)
    cw.worker.kill_s = 0.5
    seen: list = []
    cw.add_recorder(seen.append)

    def matched(rule: str, since: int = 0) -> list[str]:
        return [s.excerpt for s in seen[since:] if isinstance(s, ContentMatch) and s.rule == rule]
    tap_bytes = contentwatch.TAP_BYTES
    try:
        await cw.start()
        runner = st.runners[m.id]
        lag = LoopLag()
        begun = time.monotonic()
        # a search over the limit is a strike (logged), the rule stays on; the third within
        # 10 minutes switches it off. The other rules match all the same.
        for k in (1, 2):
            runner.send(FROM_DEVICE, CATASTROPHIC + f"ALARM {k} OK\n".encode())
            assert await until(lambda: any(
                f"content rule 1 (slow): {SLOW}" in ln and f"({k} of 3 within 10 minutes "
                "switch it off" in ln for ln in st.logs), 15), (k, st.logs)
            assert m.options.content_rules[0].enabled is True, k
        runner.send(FROM_DEVICE, CATASTROPHIC + b"ALARM 3 OK\n")
        assert await until(lambda: any("content rule 1 (slow) was switched off: " + SLOW
                                       in ln for ln in st.logs), 10), st.logs
        took = time.monotonic() - begun
        assert await until(lambda: matched("alarm") == ["ALARM 1 OK", "ALARM 2 OK",
                                                        "ALARM 3 OK"]), seen
        assert await until(lambda: len(matched("fast")) == 3), seen
        worst = lag.stop()
        assert worst < 0.25, f"the event loop was held up {worst:.2f} s"
        rule = m.options.content_rules[0]
        assert rule.enabled is False and SLOW in rule.disabled_reason, rule
        assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d ", rule.disabled_reason), rule
        off = [e for e in st.notifier.emitted if e[0] == "content_rule_off"]
        assert len(off) == 1 and off[0][4]["extra"]["rule"] == "slow" and \
            off[0][4]["extra"]["pattern"] == "(a+)+$" and SLOW in off[0][3] and \
            "(3 times within 10 minutes)" in off[0][3], off
        offs = [s for s in seen if isinstance(s, ContentRuleOff)]
        assert len(offs) == 1 and offs[0].rule == "slow" and SLOW in offs[0].reason, offs
        assert cw.worker.starts == (1 if TIMER else 7), cw.worker.starts
        print(f"watcher: (a+)+$ stopped by the worker ({'its CPU timer' if TIMER else 'a kill'})"
              f": a strike each time, switched off at the third ({took:.2f} s), written "
              f"disabled with the reason, recorded and notified (content_rule_off); the other "
              f"rules matched every line; the event loop was held up {worst * 1000:.0f} ms at "
              "most  OK")
        # M1: switched on again (the form's "Tick On"), it runs afresh: harmless traffic
        # leaves it on, and one more strike is the first of three again
        rule.enabled, rule.disabled_reason = True, ""
        cw.check()
        n = len(seen)
        runner.send(FROM_DEVICE, b"aaab\nALARM 4 OK\n")
        assert await until(lambda: matched("alarm", n) == ["ALARM 4 OK"]), seen[n:]
        await asyncio.sleep(0.3)
        assert rule.enabled is True and strikes(cw, m.id, 0) == 0
        runner.send(FROM_DEVICE, CATASTROPHIC)
        assert await until(lambda: strikes(cw, m.id, 0) == 1, 15), st.logs
        await asyncio.sleep(0.3)
        assert rule.enabled is True and len([e for e in st.notifier.emitted
                                             if e[0] == "content_rule_off"]) == 1
        print("watcher: a rule switched on again runs afresh (harmless traffic leaves it on, "
              "a strike is the first of three again)  OK")
        # H1: what the edit accepts is never switched off by a burst: 60 000 characters of
        # short lines and a long line of digits, for [0-9]+x, ERROR [0-9]+ and ALARM (\d+)
        m.options.content_rules = [
            ContentRule(name="x", match="regex", pattern="[0-9]+x", min_interval_s=1),
            ContentRule(name="err", match="regex", pattern="ERROR [0-9]+", min_interval_s=1),
            ContentRule(name="alarm", match="regex", pattern=r"ALARM (\d+)", min_interval_s=1)]
        cw.check()
        n = len(seen)
        burst = b"ok\n" * 20000 + b"0" * 60000 + b"\n" + b"ok\n" * 2000 + b"ERROR 42\nALARM 9\n"
        for i in range(0, len(burst), 4096):
            runner.send(FROM_DEVICE, burst[i:i + 4096])
        assert await until(lambda: matched("err", n) == ["ERROR 42"] and
                           matched("alarm", n) == ["ALARM 9"], 20), (seen[n:], st.logs[-5:])
        assert all(r.enabled for r in m.options.content_rules) and \
            all(strikes(cw, m.id, i) == 0 for i in range(3)), st.logs[-5:]
        print("watcher: a burst of 60 000 characters of short lines and a 60 000-digit line "
              "switch none of [0-9]+x, ERROR [0-9]+, ALARM (\\d+) off, and their matches at "
              "its end are found  OK")
        # where the timer can't stop a search (Windows): no answer nor progress within kill_s
        # ends the process; the rule is tried once more in a new process, and stuck again it
        # gets a strike; the rules after it run in a new process and match
        cw.worker.interrupt = False
        m.options.content_rules.insert(0, ContentRule(name="stuck", match="regex",
                                                      pattern="(x+)+$", min_interval_s=1))
        cw.check()
        await asyncio.sleep(1.1)   # (the rules' interval since their last report)
        n = len(seen)
        lag, starts = LoopLag(), cw.worker.starts
        runner.send(FROM_DEVICE, b"x" * 40 + b"y\nALARM 2 OK\n")
        assert await until(lambda: any("content rule 1 (stuck): one search of a line gave no "
                                       "answer within 0.5 s, twice" in ln
                                       for ln in st.logs), 10), st.logs
        assert await until(lambda: matched("alarm", n) == ["ALARM 2 OK"]), seen[n:]
        worst = lag.stop()
        assert worst < 0.25, f"the event loop was held up {worst:.2f} s"
        assert cw.worker.starts == starts + 2 and m.options.content_rules[0].enabled is True
        assert strikes(cw, m.id, 0) == 1
        print("watcher: a search the timer can't stop: the process is ended after kill_s, the "
              "rule tried again in a new one and, stuck again, given a strike; the rules after "
              "it in the batch matched  OK")
        # L5: a stop does not wait for a search under way
        cw.worker.kill_s = 30.0
        runner.send(FROM_DEVICE, b"x" * 40 + b"y\n")
        await asyncio.sleep(0.4)
        begun = time.monotonic()
        await cw.stop()
        stopped = time.monotonic() - begun
        assert stopped < 1.5 and not cw.worker.running, stopped
        cw.worker.interrupt, cw.worker.kill_s = True, 0.5
        await cw.start()
        # more traffic than the thread may hold: left out, counted, logged, and no match
        # made of the bytes on either side of the gap
        m.options.content_rules = [ContentRule(name="fast", pattern="OK", min_interval_s=1),
                                   ContentRule(name="re", match="regex", pattern="OK")]
        cw.check()
        contentwatch.TAP_BYTES = 8
        cw._ready.clear()
        await asyncio.sleep(1.2)
        n = len(seen)
        runner.send(FROM_DEVICE, b"O")
        runner.send(FROM_DEVICE, b"0123456789")
        runner.send(FROM_DEVICE, b"K")
        assert await until(lambda: any("byte(s) of traffic were not looked at" in ln
                                       for ln in st.logs)), st.logs
        await asyncio.sleep(0.5)
        assert len(seen) == n, "a match across a gap"
        # no regular expression rule left: the worker's process ends
        m.options.content_rules = [ContentRule(pattern="OK")]
        cw.check()
        assert await until(lambda: not cw.worker.running), "the worker still runs"
    finally:
        contentwatch.TAP_BYTES = tap_bytes
        await cw.stop()
    assert not cw.worker.running
    print(f"watcher: a stop doesn't wait for a search under way ({stopped:.2f} s); a gap in "
          "the traffic is logged and nothing is matched across it; the worker's process ends "
          "with the last regex rule  OK")


async def regex_fairness():
    """N2: a slow regular expression (one an edit takes) over one mapping's 1 MiB backlog
    holds up neither another mapping's text rules (the content thread doesn't wait for the
    regex process) nor, beyond a piece, its regular expressions (the mappings' pieces take
    turns)."""
    a = mapping([{"name": "slow", "match": "regex", "pattern": "[a-z]+[0-9]+",
                  "min_interval_s": 1}], id="cw0000000007")
    b = mapping([{"name": "panic", "pattern": "PANIC", "min_interval_s": 1},
                 {"name": "panic re", "match": "regex", "pattern": r"PANIC (\d+)",
                  "min_interval_s": 1}], id="cw0000000008")
    st = FakeState([a, b])
    cw = ContentWatch(st)
    seen: list = []
    cw.add_recorder(seen.append)
    await cw.start()
    try:
        line = ("abcdefghij" * 200)[:1999] + "\n"   # (long runs of letters: slow windows)
        st.runners[a.id].send(FROM_DEVICE,
                              (line * (contentwatch.TAP_BYTES // len(line) - 1)).encode())
        assert await until(lambda: bool(cw._jobs.get(a.id)), 3), "A's pieces queued"
        await asyncio.sleep(0.3)
        begun = time.monotonic()
        st.runners[b.id].send(FROM_DEVICE, b"PANIC 7\n")
        assert await until(lambda: any(s.rule == "panic" for s in seen), 3), seen
        text_after = time.monotonic() - begun
        assert await until(lambda: any(s.rule == "panic re" for s in seen), 10), seen
        regex_after = time.monotonic() - begun
        left = len(cw._jobs.get(a.id) or ())
        assert left > 10, f"A's backlog was searched first ({left} pieces left)"
        assert text_after < 1.0 and regex_after < 3.0, (text_after, regex_after)
    finally:
        await cw.stop()
    print(f"regex fairness: with a slow regular expression over another mapping's 1 MiB "
          f"backlog, a text rule reported after {text_after:.2f} s and a regular expression "
          f"after {regex_after:.2f} s ({left} of the backlog's pieces still waiting)  OK")


async def round_trips(count: int) -> float:
    """How long `count` one-byte echo round trips over a socket pair take in this loop."""
    a, b = socket.socketpair()
    ra, wa = await asyncio.open_connection(sock=a)
    rb, wb = await asyncio.open_connection(sock=b)

    async def echo() -> None:
        while data := await rb.read(64):
            wb.write(data)
            await wb.drain()
    task = asyncio.create_task(echo())
    begun = time.perf_counter()
    for _ in range(count):
        wa.write(b"x")
        await wa.drain()
        await ra.readexactly(1)
    took = time.perf_counter() - begun
    task.cancel()
    wa.close()
    wb.close()
    return took


async def loop_share():
    """M3: 20 text rules over a 1 MiB backlog (and more traffic coming) leave the event
    loop its share: the batch is searched with str.count / str.find (C code), and the
    thread yields between mappings."""
    rules = [{"name": f"r{i}", "pattern": f"WORD{i:02d} NOT HERE", "min_interval_s": 1}
             for i in range(19)] + [{"name": "hit", "pattern": "ALARM", "min_interval_s": 1}]
    m = mapping(rules, id="cw0000000006")
    st = FakeState([m])
    runner = st.runners[m.id]
    line = b"temperature 21.5 C, pressure 1013 hPa, status nominal\n"
    block = line * (64 * 1024 // len(line))

    async def feed(stop: asyncio.Event) -> None:
        while not stop.is_set():
            for i in range(0, len(block), 4096):
                runner.send(FROM_DEVICE, block[i:i + 4096])
            await asyncio.sleep(0.05)

    async def measure() -> float:
        stop = asyncio.Event()
        feeder = asyncio.create_task(feed(stop))
        try:
            return await round_trips(3000)
        finally:
            stop.set()
            await feeder
    idle = await measure()                  # (no rules: nothing watches the runner)
    cw = ContentWatch(st)
    seen: list = []
    cw.add_recorder(seen.append)
    await cw.start()
    try:
        backlog = (line * (1024 * 1024 // len(line) - 2))[:contentwatch.TAP_BYTES - 64]
        runner.send(FROM_DEVICE, backlog[:-200] + b"ALARM\n")
        cpu = time.thread_time()
        loaded = await measure()
        assert await until(lambda: any(s.rule == "hit" for s in seen), 10), "no match"
    finally:
        await cw.stop()
    ratio = loaded / idle
    assert ratio < 2.5 or loaded - idle < 0.3, (idle, loaded)
    print(f"event loop share: 3000 echo round trips {idle:.2f} s while traffic flows, "
          f"{loaded:.2f} s ({ratio:.2f}x) with 20 text rules over a 1 MiB backlog and the "
          f"traffic (the loop's own processor time meanwhile: {time.thread_time() - cpu:.2f} s)"
          "  OK")


def test_frozen_worker_entry():
    """A frozen build starts the worker as `<executable> --content-regex-worker`: the
    command line hands that to worker_main() before argparse sees it."""
    from ser2netweb import cli
    called = []
    saved = contentworker.worker_main
    contentworker.worker_main = lambda: called.append(True) or 7
    try:
        assert cli.main([contentworker.WORKER_ARG]) == 7 and called == [True]
    finally:
        contentworker.worker_main = saved
    assert contentworker.worker_command()[-1] == "ser2netweb.contentworker:worker_main"
    # the command line and environment of a frozen build's worker (workerproc, as the
    # server's other helpers): itself with WORKER_ARG, its PyInstaller variables kept (the
    # child runs from the bundle the parent unpacked) and nothing of the server's own
    import sys as _sys

    from ser2netweb import workerproc
    environ = {"PATH": "/usr/bin", "TEMP": "/tmp", "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEIx1",
               "_PYI_ARCHIVE_FILE": "/opt/s2n/ser2netweb", "_PYI_PARENT_PROCESS_LEVEL": "1",
               "_MEIPASS2": "/tmp/_MEIx1", "PYINSTALLER_RESET_ENVIRONMENT": "1",
               "SER2NETWEB_ADMIN_PASSWORD": "secret", "PYTHONPATH": "/elsewhere"}
    frozen = {k: v for k, v in environ.items()
              if k not in ("PYINSTALLER_RESET_ENVIRONMENT", "SER2NETWEB_ADMIN_PASSWORD",
                           "PYTHONPATH")}
    assert not getattr(_sys, "frozen", False)
    assert workerproc.child_env(environ) == {"PATH": "/usr/bin", "TEMP": "/tmp"}, \
        "not frozen: no bootloader variables"
    was = (getattr(_sys, "frozen", None), _sys.executable)
    _sys.frozen, _sys.executable = True, "/opt/s2n/ser2netweb"   # type: ignore[attr-defined]
    try:
        assert contentworker.worker_command() == ["/opt/s2n/ser2netweb",
                                                  "--content-regex-worker"]
        assert workerproc.child_env(environ) == frozen, workerproc.child_env(environ)
        assert "_MEIPASSX" not in workerproc.child_env({"_MEIPASSX": "1"})
    finally:
        if was[0] is None:
            del _sys.frozen
        else:
            _sys.frozen = was[0]
        _sys.executable = was[1]
    # an idle worker is stopped through its stdin (it exits by itself, status 0); a stuck
    # one is killed at once
    w = contentworker.RegexWorker(lambda msg: None)
    assert w.run(Lines().feed([("ALARM 1\n", 1)]),
                 [contentworker.Rule("k", r"ALARM (\d+)")])[0].found.total == 1
    w.stop()
    assert w.ended == 0 and not w.running, w.ended
    w.interrupt, w.kill_s = False, 0.5
    res = w.run(Lines().feed([("a" * 40 + "b\n", 1)]), [contentworker.Rule("x", "(a+)+$")])
    assert "no answer within 0.5 s, twice" in res[0].strike and w.ended not in (0, None), \
        (res, w.ended)
    w.stop()
    # the process ignores SIGINT and SIGTERM (the server stops it after its jobs)
    if hasattr(signal, "SIGTERM") and _sys.platform != "win32":
        w = contentworker.RegexWorker(lambda msg: None)
        assert w._usable() and w._proc is not None
        w._proc.send_signal(signal.SIGTERM)
        assert w.run(Lines().feed([("ALARM 2\n", 1)]),
                     [contentworker.Rule("k", r"ALARM (\d+)")])[0].found.total == 1 and \
            w.starts == 1, "a SIGTERM ended it"
        w.stop()
    print("a frozen build's regex process reaches worker_main; its command line and "
          "environment (workerproc: PyInstaller variables kept, nothing else of the "
          "server's); an idle worker exits through its stdin, a stuck one is killed; it "
          "ignores SIGTERM  OK")


async def watcher_masked():
    """With Settings -> Notifications -> "leave out personal data", content_match carries no
    excerpt (rule, direction, time, mapping only); the mapping's log and the recorders still
    get it."""
    m = mapping([{"name": "Pw", "pattern": "password", "direction": "to_device",
                  "min_interval_s": 1}], id="cw0000000003")
    st = FakeState([m])
    st.config.notifications.mask_personal_data = True
    cw = ContentWatch(st)
    seen: list[ContentMatch] = []
    cw.add_recorder(seen.append)
    await cw.start()
    try:
        st.runners[m.id].send(TO_DEVICE, b"set password hunter2\n")
        assert await until(
            lambda: st.notifier.emitted and seen and any("hunter2" in ln for ln in st.logs)
        ), st.logs
        _event, _key, _name, detail, kw = st.notifier.emitted[0]
        assert "hunter2" not in detail and "excerpt is left out" in detail, detail
        assert "excerpt" not in kw["extra"] and "excerpt_format" not in kw["extra"] and \
            kw["extra"]["rule"] == "Pw" and kw["extra"]["direction"] == "to_device" and \
            kw["extra"]["matched_at"], kw["extra"]
        assert seen[0].excerpt == "set password hunter2"
        assert any("hunter2" in ln for ln in st.logs), "the mapping's own log keeps it"
    finally:
        await cw.stop()
    print("leave out personal data: content_match without the excerpt (rule, direction, "
          "time, mapping); the log and the recorders keep it  OK")


def test_watcher():
    asyncio.run(watcher_checks())
    asyncio.run(watcher_history())
    asyncio.run(watcher_batches())
    asyncio.run(watcher_masked())
    asyncio.run(watcher_limits())
    asyncio.run(regex_fairness())
    asyncio.run(fair_budget())
    asyncio.run(line_strikes())
    asyncio.run(suppressed_once())
    asyncio.run(loop_share())


async def history_records(folder: str):
    """#227: the traffic history records each match through the hook (content-match: the
    rule, its place, the kind of match, the direction, at the time of its traffic, no
    excerpt), a rule's matches held back by the hook (held back, held), a rule switched
    off, and at most PER_MINUTE a minute per line (the rest said when the minute is over);
    in the events and in the downloads."""
    from ser2netweb.history import export as hx
    from ser2netweb.history.capture import ContentRecorder
    from ser2netweb.history.reader import HistoryReader
    from ser2netweb.history.store import HistoryStore

    m = mapping([{"name": "Err", "pattern": "ERR", "min_interval_s": 3600},
                 {"match": "hex", "pattern": "1B 5B", "direction": "to_device",
                  "min_interval_s": 3600}], id="cw0000000027")
    key = f"m-{m.id}"
    st = FakeState([m])
    store = HistoryStore(os.path.join(folder, key), key, limit=8 * 1024 * 1024, label="x",
                         kind="mapping")

    class Line:   # (what line_of() gives for the mapping: its store's events)
        def event(self, what, user="", sid=0, **details):
            store.event(what, user, sid, **details)
    st.history = SimpleNamespace(line=lambda k: Line())
    rec = ContentRecorder(st)
    rec.PER_MINUTE, rec.EVERY_S = 4, 1.0
    cw = ContentWatch(st)
    cw.add_recorder(rec)
    await cw.start()
    try:
        runner = st.runners[m.id]
        sent = time.time_ns()
        runner.send(FROM_DEVICE, b"ERR 1 secret-excerpt\n")
        runner.send(TO_DEVICE, b"\x1b[0m")
        assert await until(lambda: rec._lines.get(m.id, [0, 0])[1] == 2), rec._lines
        for i in range(5):   # (3 over the line's 4 a minute: held back, said at its end)
            runner.send(FROM_DEVICE, f"ERR {i + 2}\n".encode())
        assert await until(lambda: rec._lines[m.id][2] == 3), rec._lines
        assert await until(lambda: rec._lines[m.id][2] == 0, 5), rec._lines
        past = time.time_ns() - 60 * 10**9
        rec(contentwatch.ContentSuppressed(m.id, m.name, 0, "Err", "text", "ERR",
                                           "from_device", past - 10**10, past, 15, ""))
        rec(ContentRuleOff(m.id, m.name, 1, "1B 5B", "hex", "1B 5B", "to_device", past,
                           "too slow", ""))
    finally:
        await cw.stop()
    store.close()
    r = HistoryReader(os.path.join(folder, key), folder=True)
    evs = [e for e in r.iter_events(types=["line_event"])]
    got = [(e.attrs["what"], e.attrs.get("rule"), e.attrs.get("direction"), e.attrs.get("held"))
           for e in evs]
    assert got[:2] == [("content-match", "Err", "from_device", None),
                       ("content-match", "1B 5B", "to_device", None)], got
    first = evs[0].attrs
    assert first["rule_index"] == 0 and first["match"] == "text" and \
        "excerpt" not in first and "ts" not in first and "secret" not in json.dumps(first), first
    assert sent <= evs[0].ts <= time.time_ns(), "at the time of its traffic"
    assert evs[1].attrs["match"] == "hex" and evs[1].attrs["rule_index"] == 1, evs[1].attrs
    assert [g[0] for g in got[2:4]] == ["content-match", "content-match"], got
    assert ("content-match", None, None, 3) in got, got   # (the line's cap, said once)
    held_ev = [e for e in evs if e.attrs.get("held") == 15]
    assert held_ev and held_ev[0].attrs["why"] == "held back" and held_ev[0].attrs["rule"] == "Err" \
        and held_ev[0].ts == past, got
    off = [e for e in evs if e.attrs["what"] == "content-rule-off"]
    assert off and off[0].attrs["reason"] == "too slow" and off[0].attrs["rule_index"] == 1 \
        and off[0].ts == past, got
    viewer = evs[0].to_dict(content=False)
    assert viewer["attrs"]["what"] == "content-match", viewer   # (viewers see events)
    text = b"".join(hx.iter_export(r, "text", key=key, label="x")).decode()
    assert text.count("content-match") == len([g for g in got if g[0] == "content-match"]), text
    assert "secret" not in text, text
    jsonl = b"".join(hx.iter_export(r, "jsonl", key=key, label="x")).decode()
    assert '"content-rule-off"' in jsonl, jsonl[-500:]
    r.close()


def test_history_record():
    import shutil
    folder = tempfile.mkdtemp(prefix="s2n_content_history_")
    try:
        asyncio.run(history_records(folder))
        # ContentRecorder without a running event loop still flushes held-back counts on rollover
        from ser2netweb.history.capture import ContentRecorder
        seen: list[tuple] = []
        sync_st = SimpleNamespace(
            history=SimpleNamespace(line=lambda k: SimpleNamespace(
                event=lambda what, user="", sid=0, **d: seen.append((k, what, d)))))
        sync_rec = ContentRecorder(sync_st)
        sync_rec.PER_MINUTE, sync_rec.EVERY_S = 1, 0.05
        m_ev = contentwatch.ContentMatch("m1", "L1", "net", 0, "R", "text", "ERR", "from_device",
                                         1000, "x", "text", 0, "")
        sync_rec(m_ev)
        sync_rec(m_ev)
        sync_rec(m_ev)
        time.sleep(0.15)
        sync_rec(m_ev)
        assert any(d.get("held") == 2 and d.get("why") == "held back" for _, _, d in seen), seen
        # AppState hands every match to the traffic history
        store = ConfigStore(os.path.join(folder, "config.json"))
        cfg = AppConfig.from_dict({})
        store.save(cfg)
        state = AppState(store, cfg)
        assert any(isinstance(r, ContentRecorder) for r in state.content._recorders)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("#227 history: each match a content-match event (rule, direction, time; no excerpt), "
          "what was held back, a rule switched off, at most a line's share a minute; in the "
          "events and the downloads; AppState records them  OK")


# what a test process for regular expressions does instead of searching
TEST_WORKERS = """import os, sys, time
def _ready():
    sys.stdout.write('{"ready": true}\\n')
    sys.stdout.flush()
def hang():
    _ready()
    for line in sys.stdin:
        time.sleep(60)
def garbage():
    _ready()
    for line in sys.stdin:
        sys.stdout.write('{"k": "someone else", "n": 0, "s": []}\\n')
        sys.stdout.flush()
def silent():
    time.sleep(60)
def slow_restart():
    # the first process hangs at its first request; the next one takes 2.5 s to start,
    # then searches for real
    mark = os.path.join(os.path.dirname(os.path.abspath(__file__)), "started")
    if not os.path.exists(mark):
        open(mark, "w").close()
        return hang()
    time.sleep(2.5)
    from ser2netweb.contentworker import worker_main
    return worker_main()
"""


@contextlib.contextmanager
def worker_module():
    """TEST_WORKERS as the module s2n_test_workers, importable by a worker process."""
    import shutil
    import sys as _sys
    folder = tempfile.mkdtemp(prefix="s2n_content_workers_")
    with open(os.path.join(folder, "s2n_test_workers.py"), "w", encoding="utf-8") as fh:
        fh.write(TEST_WORKERS)
    _sys.path.insert(0, folder)
    try:
        yield folder
    finally:
        _sys.path.remove(folder)
        shutil.rmtree(folder, ignore_errors=True)


def test_worker_verdicts():
    """L9 / H1 / N10: a rule is blamed only for its own searches: a process that makes no
    progress without being busy (load, a suspend: the CPU timer on, or the processor time it
    used where there is none), one out of step, one that ended: tried once more in a new
    process, then skipped with the reason (no strike). L1: a process that never gets ready
    holds up one batch for START_WAIT_S at most, the next ones not at all (skipped, the
    reason said). N5: after a kill the new process is waited for (START_S), so a slow start
    loses nothing; the process imports neither asyncio nor subprocess."""
    import shutil
    import subprocess
    import sys as _sys
    d = tempfile.mkdtemp(prefix="s2n_content_workers_")
    with open(os.path.join(d, "s2n_test_workers.py"), "w", encoding="utf-8") as fh:
        fh.write(TEST_WORKERS)
    _sys.path.insert(0, d)
    segs = Lines().feed([("ALARM 1\n", 1)])
    rules = [contentworker.Rule("a", r"ALARM (\d+)")]
    try:
        for target, interrupt, why in (("hang", True, contentworker.HELD_UP),
                                       ("hang", False, contentworker.HELD_UP),
                                       ("garbage", True, contentworker.OUT_OF_STEP)):
            w = contentworker.RegexWorker(lambda msg: None, f"s2n_test_workers:{target}")
            w.kill_s, w.interrupt = 0.3, interrupt
            res = w.run(segs, rules)
            assert w.starts == 2 and res[0].found.total == 0, (target, w.starts, res)
            assert res[0].strike == "" and w.skipped == {"a": why}, (target, res, w.skipped)
            w.stop()
        logs: list[str] = []
        w = contentworker.RegexWorker(logs.append, "s2n_test_workers:silent")
        begun = time.monotonic()
        assert w.run(segs, rules)[0].found.total == 0
        first = time.monotonic() - begun
        begun = time.monotonic()
        res = w.run(segs, rules)
        second = time.monotonic() - begun
        assert res[0].found.total == 0 and res[0].unsearched == len(segs[0].text) and \
            w.skipped == {"a": contentworker.NOT_READY}, (res, w.skipped)
        assert first < contentworker.START_WAIT_S + 1 and second < 0.2, (first, second)
        w.abort()
        w.stop()
        # a slow start after a kill: waited for, the rules found what is there
        w = contentworker.RegexWorker(lambda msg: None, "s2n_test_workers:slow_restart")
        w.kill_s = 0.3
        begun = time.monotonic()
        res = w.run(segs, rules + [contentworker.Rule("b", r"ALARM \d")])
        took = time.monotonic() - begun
        assert [r.found.total for r in res] == [1, 1] and w.starts == 2 and not w.skipped, \
            (res, w.starts, w.skipped)
        assert took >= 2.5, took
        w.stop()
    finally:
        _sys.path.remove(d)
        shutil.rmtree(d, ignore_errors=True)
    out = subprocess.run([_sys.executable, "-I", "-c",
                          "import sys; sys.path.insert(0, sys.argv[1]); "
                          "import ser2netweb.contentworker; "
                          "print('asyncio' in sys.modules, 'subprocess' in sys.modules)", ROOT],
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["False", "False"], (out.stdout, out.stderr)
    print(f"worker verdicts: no progress without being busy, a reply out of step: tried "
          f"again, then skipped with the reason, no strike; a process that never gets ready "
          f"held one batch {first:.1f} s, the next {second * 1000:.0f} ms (skipped, said); a "
          f"slow start after a kill waited for ({took:.1f} s), nothing lost; the process "
          "imports no asyncio  OK")


def test_strike_scope():
    """N8: a slow search is skipped and the rule's other lines are searched (one strike for
    the batch); after SLOW_PER_BATCH slow searches the rest is not searched, and how much is
    said."""
    w = contentworker.RegexWorker(lambda msg: None)
    try:
        if not TIMER:   # (without a CPU timer a search can't be stopped, only the process)
            print("SKIP strike scope: no CPU timer here (the process is killed instead)")
            return
        slow = "a" * 40 + "b"
        text = slow + "\nPANIC 1\n" + "filler\n" * 2000 + "PANIC 2\n"
        res = w.run(Lines().feed([(text, 1)]), [contentworker.Rule("x", r"(a+)+$|PANIC \d")])
        assert res[0].found.total == 2 and res[0].strike and res[0].unsearched == 0, res
        many = (slow + "\n") * 5 + "PANIC 3\n"
        # L6: a slow search of a group of short lines, each of them fast: no strike
        group = w.run(Lines().feed([("abc def\n" * 400, 1)]),
                      [contentworker.Rule("g", r"[^,]{0,1000}[^,]{0,1000}ERRX")])
        assert group[0].strike == "" and group[0].found.total == 0, group
        res = w.run(Lines().feed([(many, 1)]), [contentworker.Rule("x", r"(a+)+$|PANIC \d")])
        assert res[0].found.total == 0 and res[0].strike and \
            len(many) - 3 * (len(slow) + 1) <= res[0].unsearched <= len(many) - len(slow), res
    finally:
        w.stop()
    print(f"strike scope: a slow line skipped, the rule's other lines searched; after "
          f"{contentworker.SLOW_PER_BATCH} slow searches the rest is not, and counted  OK")


# ------------------------------------------------------------------------------ payloads
MATCH = ContentMatch("cw0000000001", "PLC-1", "net", 2, "Overheat", "regex",
                     r"TEMP=(\d+)", "from_device", 1765530000123000000,
                     "<!channel> TEMP=98 & rising", "text", 4, "bench-7")


def test_payloads():
    body = notify.webhook_body("json", "content_match", MATCH.mapping, MATCH.detail(),
                               name="bench-7", extra=MATCH.payload())
    assert body["event"] == "content_match" and body["mapping"] == "PLC-1" and \
        body["node"] == "bench-7", body
    for key in ("mapping_id", "rule", "rule_index", "match", "pattern", "direction",
                "matched_at", "excerpt", "excerpt_format", "more_matches"):
        assert body[key] == MATCH.payload()[key], key
    assert body["matched_at"] == MATCH.when() and body["excerpt"] == "<!channel> TEMP=98 & rising"
    # extra never takes the place of the usual fields
    clash = notify.webhook_body("json", "content_match", "PLC-1", "d", extra={"event": "x",
                                                                             "mapping": "y"})
    assert clash["event"] == "content_match" and clash["mapping"] == "PLC-1", clash
    slack = notify.webhook_body("slack", "content_match", "PLC-1", MATCH.detail())["text"]
    assert "&lt;!channel&gt; TEMP=98 &amp; rising" in slack and "<!" not in slack, slack
    assert notify.webhook_body("slack", "device_lost", "A&B", "x")["text"].count("A&B") == 1, \
        "the other events are sent as before"
    discord = notify.webhook_body("discord", "content_match", "PLC-1", MATCH.detail())
    assert discord["allowed_mentions"] == {"parse": []} and "TEMP=98" in discord["content"]
    tele = notify.webhook_body("telegram", "content_match", "PLC-1", MATCH.detail(), "42")
    assert tele["chat_id"] == "42" and "Overheat" in tele["text"] and "4 more matches" in tele["text"]
    card = notify.webhook_body("teams", "content_match", "PLC-1", MATCH.detail())
    blocks = card["attachments"][0]["content"]["body"]
    assert "traffic content matched" in blocks[0]["text"] and \
        blocks[1]["inlines"][0]["text"] == MATCH.detail(), blocks
    # M5: what a device or a client sent can't become a link under another text, emphasis,
    # a mention or a heading in the chat apps
    evil = MATCH._replace(excerpt="reboot [Reset your password](https://evil.example/login) "
                                  "**URGENT** <@123> @everyone\n# head")
    for event in ("content_match", "content_rule_off"):
        text = notify.webhook_body("discord", event, "PLC-1", evil.detail())["content"]
        assert "\\[Reset your password\\]\\(https\\://evil.example/login\\)" in text and \
            "\\*\\*URGENT\\*\\*" in text and "\\<\\@123\\>" in text and "\n\\# head" in text and \
            "](" not in text, text
        assert text.startswith("ser2netweb "), "the title as it is"
        card = notify.webhook_body("teams", event, "PLC-1", evil.detail())
        shown = card["attachments"][0]["content"]["body"][1]
        assert shown["type"] == "RichTextBlock" and shown["inlines"] == [
            {"type": "TextRun", "text": evil.detail()}], shown
        slack = notify.webhook_body("slack", event, "PLC-1", evil.detail())["text"]
        assert "&lt;@123&gt;" in slack and "<@" not in slack, slack
    other = notify.webhook_body("discord", "device_lost", "PLC-1", "**x**")["content"]
    assert other.endswith("**x**"), "the other events are sent as before"
    card = notify.webhook_body("teams", "device_lost", "PLC-1", "**x**")
    assert card["attachments"][0]["content"]["body"][1]["text"] == "**x**"
    for fmt in ("slack", "discord", "telegram", "teams", "json"):
        notify.webhook_body(fmt, "content_match", "PLC-1", MATCH.detail(), "1", extra={})
    assert "content_match" in NOTIFY_EVENTS and "content_match" not in NOTIFY_DEFAULT_EVENTS
    assert notify.title("content_match") == "traffic content matched"
    assert NotificationSettings.from_dict({"events": ["content_match"]}).events == ["content_match"]
    print("payloads: JSON (mapping id and name, rule, direction, time, excerpt, node, the "
          "matches held back), Slack, Discord and Teams as plain text (no ping, no masked "
          "link, no emphasis), Telegram  OK")


async def delivery(hook_port: int, smtp_port: int):
    st = SimpleNamespace(logs=[], log=lambda m: st.logs.append(m))
    s = NotificationSettings.from_dict({
        "enabled": True, "events": ["content_match"], "repeat_s": 3600,
        "webhook_url": f"http://127.0.0.1:{hook_port}/hook", "webhook_format": "json",
        "email_to": "ops@example.com", "smtp_host": "127.0.0.1", "smtp_port": smtp_port,
        "smtp_security": "none"})
    st.config = SimpleNamespace(notifications=s, mappings=[], admin_ui=AdminUI(),
                                instance_id="0123456789abcdef")
    n = notify.Notifier(st)
    worker = asyncio.create_task(n._worker(n._content_queue))
    try:
        before_hooks, before_mails = len(RECEIVED), len(MAILS)
        for _ in range(2):   # the rule decides how often: no repeat_s for this event
            assert n.emit("content_match", "content:m1:2", "PLC-1", MATCH.detail(),
                          extra=MATCH.payload(), repeat_s=0)
        assert await until(lambda: len(RECEIVED) >= before_hooks + 2
                           and len(MAILS) >= before_mails + 2, 8), (RECEIVED[-2:], st.logs)
        path, body = RECEIVED[-1]
        assert path == "/hook" and body["event"] == "content_match" and \
            body["mapping_id"] == "cw0000000001" and body["excerpt"].endswith("& rising") and \
            body["instance_id"] == "0123456789abcdef", body
        _rcpt, raw = MAILS[-1]
        mail = email.message_from_string(raw, policy=email.policy.default)
        assert "traffic content matched" in mail["Subject"] and \
            "<!channel> TEMP=98 & rising" in mail.get_content() and \
            "(4 more matches since the last notification)" in mail.get_content(), raw
        assert not n.emit("device_lost", "m1", "PLC-1", "gone"), "not ticked"
        assert n.emit("content_match", "content:m1:3", "PLC-1", "d", extra={"x": 1}) is True
        assert not n.emit("content_match", "content:m1:3", "PLC-1", "d"), \
            "without repeat_s the settings' interval holds"
    finally:
        worker.cancel()
    print("delivery: content_match to a local webhook (the JSON payload) and SMTP server; the "
          "rule's interval, not repeat_s  OK")


async def budgets():
    """H2 / N1: content_match has a queue and a sender of its own (its budget is
    contentwatch's): content matches can't hold up or use up device_lost; content_rule_off
    goes with the device events (it is rare and must arrive); an event left out (budget,
    full queue) doesn't count for its repeat interval, and the log names the rule. L7:
    content_rule_off also goes where only content_match is ticked."""
    st = SimpleNamespace(logs=[], log=lambda m: st.logs.append(m))
    s = NotificationSettings.from_dict({
        "enabled": True, "events": ["content_match", "device_lost"], "repeat_s": 300,
        "webhook_url": "http://127.0.0.1:9/hook", "webhook_format": "json"})
    st.config = SimpleNamespace(notifications=s, mappings=[], admin_ui=AdminUI(),
                                instance_id="0123456789abcdef")
    n = notify.Notifier(st)
    sent: list[str] = []

    async def deliver(event, mapping, detail, **_kw):
        if event == "content_match":
            await asyncio.sleep(0.05)   # (a slow endpoint)
        sent.append(event)
        return []
    n.deliver = deliver   # type: ignore[method-assign]
    tasks = [asyncio.create_task(n._worker(n._queue)),
             asyncio.create_task(n._worker(n._content_queue))]
    try:
        for i in range(25):
            assert n.emit("content_match", f"content:m1:{i}", "PLC-1", "d", repeat_s=0)
        assert n.emit("device_lost", "m1", "PLC-1", "gone")
        assert n.emit("content_rule_off", "content-off:m1:3", "PLC-1", "off",
                      extra={"rule": "Slow"}, repeat_s=0)
        assert await until(lambda: "device_lost" in sent and "content_rule_off" in sent, 2), \
            sent
        assert max(sent.index("device_lost"), sent.index("content_rule_off")) < 4, \
            "held up behind the content matches"
        assert await until(lambda: sent.count("content_match") == 25, 5), sent
        # the device events' own budget: the 20th more in a minute is left out, and it
        # does not count as sent for its repeat interval; the log names a rule
        for i in range(2, 1 + notify.MAX_PER_MINUTE):
            assert n.emit("device_lost", f"m{i}", "PLC-1", "gone")
        assert n.emit("content_rule_off", "content-off:m1:4", "PLC-1", "off",
                      extra={"rule": "Other"}, repeat_s=0)
        assert await until(lambda: n._queue.empty(), 5)
        await asyncio.sleep(0.1)
        assert sent.count("device_lost") + sent.count("content_rule_off") == \
            notify.MAX_PER_MINUTE, sent
        assert ("content_rule_off", "content-off:m1:4") not in n._last
        assert any("not sent: content_rule_off PLC-1 rule 'Other'" in ln for ln in st.logs), \
            st.logs
        assert n.emit("content_rule_off", "content-off:m1:4", "PLC-1", "off", repeat_s=0), \
            "queued again at once"
    finally:
        for t in tasks:
            t.cancel()
    # a full queue: not queued, and not counted for the repeat interval
    full = notify.Notifier(st)
    for i in range(notify.CONTENT_QUEUE):
        assert full.emit("content_match", f"content:m:{i}", "PLC-1", "d", repeat_s=0)
    assert not full.emit("content_match", "content:m:x", "PLC-1", "d", repeat_s=0)
    assert ("content_match", "content:m:x") not in full._last
    assert full.emit("content_rule_off", "content-off:m:9", "PLC-1", "d", repeat_s=0), \
        "the switch-off notice doesn't wait behind the matches"
    # L7: content_rule_off where only content_match is ticked
    fresh = notify.Notifier(st)
    assert fresh.emit("content_rule_off", "content-off:m:1", "PLC-1", "d", repeat_s=0)
    s.events = ["device_lost"]
    assert not fresh.emit("content_rule_off", "content-off:m:2", "PLC-1", "d", repeat_s=0)
    print("budgets: content_match's own queue: device_lost and content_rule_off neither held "
          "up nor left out for it; one left out doesn't count for its repeat interval, the "
          "log names the rule; content_rule_off also where only content_match is ticked  OK")


async def fair_budget():
    """N1 / M1 / L11: the content notifications' budget is shared fairly: a rule sends at
    most RULE_PER_MINUTE a minute, the rules that notified within RARE_S share REPEAT_SHARE
    of NOTIFY_PER_MINUTE. A notification held back waits, its match logged at once; the
    content thread tries the waiting ones every tick, the rule whose last notification is the
    oldest first, so a burst of first alerts all go out within a minute or two, and chatty
    rules can't starve a regular one. One the notifier could not queue waits the same way."""
    rules = [{"name": f"r{i:02d}", "pattern": f"R{i:02d}", "min_interval_s": 60}
             for i in range(12)]
    m = mapping(rules, id="cw0000000009")
    st = FakeState([m])
    st.config.notifications.enabled = True
    st.config.notifications.events = ["content_match"]
    now = [1000.0]
    cw = ContentWatch(st, clock=lambda: now[0])

    def notified(name: str = "", events=None) -> list:
        return [e for e in (st.notifier.emitted if events is None else events)
                if e[0] == "content_match" and (not name or e[4]["extra"]["rule"] == name)]
    await cw.start()
    try:
        # twelve rules' first alerts in one second: ten go out, two wait (their matches
        # logged at once) and go out when the budget has room, with no further match
        st.runners[m.id].send(FROM_DEVICE,
                              "".join(f"R{i:02d} up\n" for i in range(12)).encode())
        assert await until(lambda: len(notified()) == 10), notified()
        await asyncio.sleep(0.3)
        assert len(notified()) == 10
        for name in ("r10", "r11"):
            assert any(f"content rule '{name}' matched what the device sent: R{name[1:]} up "
                       "(its notification waits" in ln for ln in st.logs), st.logs
        now[0] += 61
        assert await until(lambda: len(notified()) == 12, 3), notified()
        assert [e[4]["extra"]["excerpt"] for e in notified()[10:]] == ["R10 up", "R11 up"]
        # one the notifier can't queue waits again and goes out on a later tick
        refusals = [2]

        def refuse(event, key, name, detail="", **kw):
            st.notifier.emitted.append((event, key, name, detail, kw))
            if refusals[0]:
                refusals[0] -= 1
                return False
            return True
        st.notifier.emit = refuse   # type: ignore[method-assign]
        now[0] += 61
        st.runners[m.id].send(FROM_DEVICE, b"R00 again\n")
        assert await until(lambda: len(notified("r00")) == 4, 5), notified("r00")
        assert all(e[4]["extra"]["excerpt"] == "R00 again" for e in notified("r00")[1:])
        assert any("not queued: content_match line rule 'r00' (it is tried again)" in ln
                   for ln in st.logs), st.logs
    finally:
        st.notifier.__dict__.pop("emit", None)
        await cw.stop()
    # an hour of two chatty rules (a match every second) and a regular one (every 90 s),
    # driven directly (a fake clock, the ticks by hand): the regular one is notified at
    # each match, within its interval of the last
    m2 = mapping([{"name": "hb0", "pattern": "HB0", "min_interval_s": 1},
                  {"name": "hb1", "pattern": "HB1", "min_interval_s": 1},
                  {"name": "door", "pattern": "DOOR", "min_interval_s": 60}], id="cw0000000010")
    st2 = FakeState([m2])
    st2.config.notifications.enabled = True
    st2.config.notifications.events = ["content_match"]
    clock = [0.0]
    cw2 = ContentWatch(st2, clock=lambda: clock[0])
    cw2.loop = asyncio.get_running_loop()
    sig = ("utf-8", "net", ())
    w = cw2._build(m2, list(enumerate(m2.options.content_rules)), sig, None)
    cw2._watched[m2.id], cw2._view = w, (w,)
    hb0, hb1, door = w.rules
    sent: list[tuple[float, str]] = []
    cw2.report = lambda match, token=None, logged=False: sent.append(   # type: ignore[method-assign]
        (clock[0], match.rule))
    for second in range(3600):
        clock[0] = float(second)
        for r in (hb0, hb1) + ((door,) if second % 90 == 30 else ()):
            cw2._found(w, r, FROM_DEVICE, Found(1, [(second, r.label)]))
        with cw2._lock:
            cw2._serve(clock[0])
        await asyncio.sleep(0)
    doors = [t for t, name in sent if name == "door"]
    gaps = [b - a for a, b in zip(doors, doors[1:], strict=False)]
    assert len(doors) == 40 and max(gaps) <= 120, (len(doors), max(gaps))
    counts = {name: sum(1 for _t, n in sent if n == name) for name in ("hb0", "hb1")}
    assert all(c <= contentwatch.RULE_PER_MINUTE * 60 for c in counts.values()), counts
    print(f"fair budget: {contentwatch.NOTIFY_PER_MINUTE} a minute, the regular rules sharing "
          f"{contentwatch.REPEAT_SHARE}, one rule {contentwatch.RULE_PER_MINUTE}: twelve first "
          "alerts in a second all out within 61 s, their matches logged at once; one not "
          "queued goes out on a later tick; beside two chatty rules a regular one got all "
          f"{len(doors)} of its notifications, at most {max(gaps):.0f} s apart  OK")


async def line_strikes():
    """L3: a line searched again (a look at a pause, the line's end) gives one strike, however
    often its search is slow; a line that ends where a look reached is not searched again."""
    if not TIMER:   # (without a CPU timer a search can't be stopped, only the process)
        print("SKIP line strikes: no CPU timer here")
        return
    m = mapping([{"name": "b", "match": "regex", "pattern": "(b+)+$", "min_interval_s": 1}],
                id="cw0000000011")
    st = FakeState([m])
    mono = [10 ** 12]
    monotonic = contentwatch.mono_ns
    contentwatch.mono_ns = lambda: mono[0]
    cw = ContentWatch(st)
    await cw.start()
    try:
        runner = st.runners[m.id]
        runner.send(FROM_DEVICE, b"b" * 40 + b"!")
        await asyncio.sleep(0.3)
        mono[0] += 2 * 10 ** 9   # (a pause: the line gets its look)
        assert await until(lambda: strikes(cw, m.id, 0) == 1, 5), st.logs
        for _ in range(3):   # (more of the line, more looks: each search slow again)
            runner.send(FROM_DEVICE, b".")
            await asyncio.sleep(0.3)
            mono[0] += 2 * 10 ** 9
            await asyncio.sleep(0.6)
        runner.send(FROM_DEVICE, b"\n")
        await asyncio.sleep(0.6)
        assert strikes(cw, m.id, 0) == 1 and m.options.content_rules[0].enabled is True, \
            (strikes(cw, m.id, 0), st.logs)
        runner.send(FROM_DEVICE, b"b" * 40 + b"!\n")   # (another line: its own strike)
        assert await until(lambda: strikes(cw, m.id, 0) == 2, 5), st.logs
    finally:
        contentwatch.mono_ns = monotonic
        await cw.stop()
    print("line strikes: a slow line looked at four times, then ended, gave one strike; the "
          "next slow line its own  OK")


async def suppressed_once():
    """L7: a regex rule's history window is closed (its ContentSuppressed record given) only
    once the regular expressions have searched what is queued, so a late match of that window
    makes no second record of it."""
    m = mapping([{"name": "re", "match": "regex", "pattern": "E", "min_interval_s": 3600}],
                id="cw0000000012")
    st = FakeState([m])
    cw = ContentWatch(st)
    cw.loop = asyncio.get_running_loop()
    w = cw._build(m, list(enumerate(m.options.content_rules)), ("utf-8", "net", ()), None)
    cw._watched[m.id], cw._view = w, (w,)
    seen: list = []
    cw.add_recorder(seen.append)
    mono = [10 ** 12]
    monotonic = contentwatch.mono_ns
    contentwatch.mono_ns = lambda: mono[0]
    try:
        r = w.rules[0]
        start = mono[0]
        cw._emit(cw._found(w, r, FROM_DEVICE, Found(
            25, [(i, f"E{i}") for i in range(10)], tuple(start + i for i in range(10)))))
        mono[0] += int(contentwatch.HISTORY_WINDOW_S * 1e9) + 1
        w.backlog = 100   # (the regex thread is behind: a piece of that window waits)
        cw._close_windows((w,))
        late = cw._found(w, r, FROM_DEVICE, Found(5, [(20, "E late")], (start + 20,)))
        cw._emit(late)
        w.backlog = 0
        cw._close_windows((w,))
        cw._close_windows((w,))
        await asyncio.sleep(0.05)
    finally:
        contentwatch.mono_ns = monotonic
    offs = [s for s in seen if isinstance(s, contentwatch.ContentSuppressed)]
    assert [o.suppressed for o in offs] == [20], offs
    print("history: a window's ContentSuppressed record once, after the queued pieces, "
          "with all it left out  OK")


# ------------------------------------------------------------------------------ upgrade
def test_upgrade():
    fixtures = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..", "fixtures",
                                             "config-*.json")))
    assert fixtures
    for path in fixtures:
        with open(path, encoding="utf-8") as fh:
            original = json.load(fh)
        cfg = AppConfig.from_dict(copy.deepcopy(original))
        saved = json.loads(json.dumps(cfg.to_dict()))
        assert not any("content_rules" in m["options"] for m in saved["mappings"]), path
        assert not any("content" in n for n in cfg.load_notes), (path, cfg.load_notes)
        if "notifications" in original:
            assert saved["notifications"]["events"] == [
                e for e in original["notifications"].get("events", NOTIFY_DEFAULT_EVENTS)
                if e in NOTIFY_EVENTS], path
            assert "content_match" not in saved["notifications"]["events"], path
    d = tempfile.mkdtemp(prefix="s2n_content_up_")
    try:
        with open(fixtures[-1], encoding="utf-8") as fh:
            original = json.load(fh)
        cfg = AppConfig.from_dict(copy.deepcopy(original))
        cfg.mappings[0].options.content_rules = [
            ContentRule(name="Boot", pattern="U-Boot", direction="both", min_interval_s=600),
            ContentRule(match="hex", pattern="02 FF", enabled=False)]
        store = ConfigStore(os.path.join(d, "config.json"))
        store.save(cfg)
        again = store.load()
        # (a Linux fixture's update folder is another system's folder on Windows: kept, not
        # used, and noted; a file saved by a build before 3.8.0 moves the bootloader
        # settings to the mappings at its load, noted — neither is this test's concern)
        notes = [n for n in again.load_notes if "a folder of another system" not in n
                 and not n.startswith("bootloader: mapping ")]
        assert notes == [], again.load_notes
        assert again.mappings[0].options.content_rules == cfg.mappings[0].options.content_rules
        on_disk = json.load(open(store.path, encoding="utf-8"))
        assert on_disk["mappings"][0]["options"]["content_rules"][0] == {
            "name": "Boot", "match": "text", "pattern": "U-Boot", "direction": "both",
            "min_interval_s": 600, "enabled": True, "disabled_reason": ""}, on_disk["mappings"][0]["options"]
        assert all("content_rules" not in m["options"] for m in on_disk["mappings"][1:])
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)
    print(f"upgrade: {len(fixtures)} config fixtures load and save without content_rules (and "
          "content_match not ticked); rules round-trip through config.json  OK")


# ------------------------------------------------------------------------------ live / default
async def live_checks(d: str):
    store = ConfigStore(os.path.join(d, "config.json"))
    rule = {"name": "Boot", "pattern": "U-Boot", "min_interval_s": 1}
    cfg = AppConfig.from_dict({
        "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                   "role": "admin", "pwd_version": 1}],
        "mappings": [{**BASE, "id": "live00000001", "enabled": True,
                      "options": {"content_rules": [rule]}}]})
    store.save(cfg)
    state = AppState(store, cfg)
    runner = Runner()

    class Supervisor:   # (what live.revert asks of it; the runner is the test's)
        def get_runner(self, mid):
            return runner

        async def remove_mapping(self, mid):
            pass

        async def ensure_running(self, m):
            return True, "", False

        async def apply_pools(self, pools):
            pass
    state.supervisor = Supervisor()
    cw = ContentWatch(state)
    state.content = cw
    seen: list[ContentMatch] = []
    cw.add_recorder(seen.append)
    await cw.start()
    try:
        def on_disk() -> list | None:
            # (Windows: the file can't be opened while the app replaces it — read again)
            try:
                with open(store.path, encoding="utf-8") as fh:
                    doc = json.load(fh)
            except (PermissionError, ValueError):
                return None
            return doc["mappings"][0]["options"].get("content_rules")
        async with state.edit_config() as edit:
            state.config.mappings[0].options.content_rules = [
                ContentRule(name="Panic", pattern="Kernel panic", direction="both",
                            min_interval_s=1)]
        assert edit.live and not edit.saved, "a change of the rules is live"
        assert on_disk() == [{**ContentRule(**rule).__dict__}], on_disk()
        assert live.mapping_change(state, "live00000001") == "changed"
        cw.check()
        runner.send(TO_DEVICE, b"Kernel panic - not syncing\n")
        runner.send(FROM_DEVICE, b"U-Boot 2024.01\n")
        assert await until(lambda: seen) and seen[0].rule == "Panic", "the live rules run"
        await asyncio.sleep(0.3)
        assert [s.rule for s in seen] == ["Panic"], seen
        await live.save_default(state, mappings=["live00000001"])
        assert on_disk()[0]["name"] == "Panic" and on_disk()[0]["direction"] == "both"
        assert live.mapping_change(state, "live00000001") is None
        async with state.edit_config():
            state.config.mappings[0].options.content_rules = []
        assert on_disk()[0]["name"] == "Panic", "the default keeps its rules"
        cw.check()
        assert not runner.monitors, "no rules live: nothing watched"
        await live.revert(state, mappings=["live00000001"])
        assert state.config.mappings[0].options.content_rules[0].name == "Panic"
        cw.check()
        assert len(runner.monitors) == 1, "back to default: its rules run again"
        # a regular expression switched off by the worker: disabled with the reason in the
        # live rules and in the default (config.json), so it stays off after a restart;
        # nothing shows as a live change
        slow = ContentRule(name="Slow", match="regex", pattern="(a+)+$", min_interval_s=1)
        async with state.edit_config():
            state.config.mappings[0].options.content_rules.append(slow)
        await live.save_default(state, mappings=["live00000001"])
        emitted: list[tuple] = []
        state.notifier.emit = lambda *a, **k: emitted.append((a, k)) or True
        cw.worker.kill_s = 0.5
        cw.check()
        for k in (1, 2, 3):   # (a strike a batch: three switch it off)
            runner.send(FROM_DEVICE, CATASTROPHIC)
            assert await until(lambda: strikes(cw, "live00000001", 1) in (k, -1), 15), k
        assert await until(lambda: ((on_disk() or [{}, {}])[1].get("enabled") is False), 10), \
            on_disk()
        assert SLOW in on_disk()[1]["disabled_reason"], on_disk()
        assert state.config.mappings[0].options.content_rules[1].enabled is False
        assert live.mapping_change(state, "live00000001") is None, "the default is off too"
        assert [a[0] for a, _k in emitted] == ["content_rule_off"], emitted
        assert AppConfig.from_dict(json.load(open(store.path, encoding="utf-8"))).mappings[
            0].options.content_rules[1].disabled_reason == on_disk()[1]["disabled_reason"]
    finally:
        await cw.stop()
    print("live and default: a change of the rules is live (config.json keeps the default), "
          "the watcher runs the live rules, save-default writes them, revert brings them "
          "back; a rule the worker switched off is written disabled in both, with its "
          "reason  OK")


def test_live():
    d = tempfile.mkdtemp(prefix="s2n_content_live_")
    try:
        asyncio.run(live_checks(d))
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------------------ REST and form
def call(base: str, method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_rest_and_form():
    spec = json.loads(json.dumps(openapi_spec(None)))
    schemas = spec["components"]["schemas"]
    opts = schemas["MappingOptions"]["properties"]["content_rules"]
    assert opts["items"] == {"$ref": "#/components/schemas/ContentRule"} and \
        "content_match" in opts["description"], opts
    rule = schemas["ContentRule"]["properties"]
    assert rule["match"]["enum"] == ["text", "regex", "hex"] and \
        rule["direction"]["enum"] == ["from_device", "to_device", "both"] and \
        rule["min_interval_s"]["default"] == 60 and rule["enabled"]["default"] is True, rule
    port = free_port()
    config = {"users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                         "role": "admin", "pwd_version": 1}],
              "api_token_hash": auth.hash_token(TOKEN), "api_token_role": "operator",
              # a rule this machine finds too slow, stored already (by hand, a faster node)
              "mappings": [{**copy.deepcopy(BASE), "id": "stored000001", "name": "stored",
                            "enabled": False,
                            "serial": {"port": "/dev/s2n-ca-stored"},
                            "network": {"bind_ip": "127.0.0.1", "port": free_port()},
                            "options": {"content_rules": [
                                {"name": "kv", "match": "regex", "pattern": "(a+)+$"}]}}]}
    with Server(config) as srv:
        st, info = call(srv.base, "GET", "/api/v1/info")
        assert st == 200 and "content-alerts" in info["features"], info
        body = {"name": "rest-line", "enabled": False, "serial": {"port": "/dev/s2n-ca-rest"},
                "network": {"bind_ip": "127.0.0.1", "port": port},
                "options": {"content_rules": [{"name": "Boot", "pattern": "U-Boot"}]}}
        st, doc = call(srv.base, "POST", "/api/v1/mappings", body)
        assert st in (200, 201), (st, doc)
        mid = doc["id"]
        assert doc["options"]["content_rules"] == [
            {"name": "Boot", "match": "text", "pattern": "U-Boot", "direction": "from_device",
             "min_interval_s": 60, "enabled": True, "disabled_reason": ""}], doc["options"]
        st, doc = call(srv.base, "PATCH", f"/api/v1/mappings/{mid}", {"options": {
            "content_rules": [{"match": "regex", "pattern": "(a|a)*b"}]}})
        assert st == 400 and "Content rule 1: one search of a test text took longer than 1 s " \
            "on this machine" in json.dumps(doc), (st, doc)
        st, doc = call(srv.base, "PATCH", f"/api/v1/mappings/{mid}", {"options": {
            "content_rules": [{"match": "regex", "pattern": ".*a.*b"}]}})
        assert st == 200 and any(w.startswith("Content rule 1: ")   # (the time: the machine's)
                                 for w in doc.get("warnings", [])), (st, doc)
        for change in ({"serial": {"baudrate": 115200}}, {"name": "stored-2"}):
            st, doc = call(srv.base, "PATCH", "/api/v1/mappings/stored000001", change)
            assert st == 200, ("a stored rule held up an unrelated edit", change, st, doc)
        # M2: a PATCH whose new regular expressions take a while to test (refused after it:
        # slow on any machine) holds up no other edit (the test runs before the
        # configuration lock is taken)
        slow_rules = [{"match": "regex", "pattern": r"(a+)+$" + " " * i} for i in range(2)]
        result: dict = {}

        def slow_patch() -> None:
            begun = time.monotonic()
            result["a"] = call(srv.base, "PATCH", f"/api/v1/mappings/{mid}",
                               {"options": {"content_rules": slow_rules}})
            result["took"] = time.monotonic() - begun
        thread = threading.Thread(target=slow_patch)
        thread.start()
        time.sleep(0.3)
        begun = time.monotonic()
        st, doc = call(srv.base, "PATCH", "/api/v1/mappings/stored000001",
                       {"serial": {"baudrate": 57600}})
        other = time.monotonic() - begun
        thread.join(60)
        assert st == 200 and result["a"][0] == 400, (st, doc, result)
        assert other < 1.0 and result["took"] > 1.5, (other, result["took"])
        st, doc = call(srv.base, "PATCH", f"/api/v1/mappings/{mid}", {"options": {
            "content_rules": [{"match": "regex", "pattern": r"^(\w+\s)*\w+$"}]}})
        assert st == 200 and any(w.startswith("Content rule 1: a repeated group")
                                 for w in doc.get("warnings", [])), (st, doc)
        st, doc = call(srv.base, "PATCH", f"/api/v1/mappings/{mid}", {"options": {
            "content_rules": [{"match": "hex", "pattern": "1B 5B", "direction": "both",
                               "min_interval_s": 5}]}})
        assert st == 200 and doc["options"]["content_rules"][0]["pattern"] == "1B 5B", doc
        st, doc = call(srv.base, "PATCH", f"/api/v1/mappings/{mid}",
                       {"options": {"content_rules": []}})
        assert st == 200 and "content_rules" not in doc["options"], doc["options"]
        b = Browser(srv.base)
        b.login("admin", PW)
        st, _h, page = b.get("/settings")
        assert st == 200 and 'name="notify_event_content_match"' in page and \
            "Sends an excerpt of the traffic" in page
        st, _h, form = b.get(f"/api/mappings/{mid}/form")
        assert st == 200 and "data-content-rules" in form and \
            'name="opt_content_rules_shown" value="0"' in form and "Add a rule" in form, form[:300]
        # the form's save: the rows it posts
        fields = {"id": mid, "name": "rest-line", "kind": "net", "serial_port": "/dev/s2n-ca-rest",
                  "serial_baudrate": "9600", "serial_bytesize": "8", "serial_parity": "N",
                  "serial_stopbits": "1", "serial_flowcontrol": "none",
                  "network_mode": "server", "network_protocol": "raw",
                  "network_bind_ip": "127.0.0.1", "network_port": str(port),
                  "network_max_connections": "1", "opt_idle_timeout_s": "0",
                  "opt_content_rules_shown": "3",
                  "opt_cr0_name": "Panic", "opt_cr0_match": "text",
                  "opt_cr0_pattern": "Kernel panic", "opt_cr0_direction": "both",
                  "opt_cr0_interval_s": "120", "opt_cr0_enabled": "on",
                  "opt_cr0_reason": "stale",   # (switched on: the reason goes)
                  "opt_cr1_name": "", "opt_cr1_pattern": "",   # an empty row: left out
                  "opt_cr2_name": "Esc", "opt_cr2_match": "hex", "opt_cr2_pattern": "1b 5b",
                  "opt_cr2_direction": "to_device", "opt_cr2_interval_s": "5",
                  "opt_cr2_reason": "too slow"}   # (off: the reason stays)
        st, _h, out = b.post("/api/mappings/save", fields, htmx=True)
        assert st == 200 and "banner error" not in out, out[:2000]
        st, _h, form = b.get(f"/api/mappings/{mid}/form")
        assert "Switched off by ser2netweb: too slow." in form, form
        saved = next(m for m in srv.live_config(b)["mappings"] if m["id"] == mid)
        assert saved["options"]["content_rules"] == [
            {"name": "Panic", "match": "text", "pattern": "Kernel panic", "direction": "both",
             "min_interval_s": 120, "enabled": True, "disabled_reason": ""},
            {"name": "Esc", "match": "hex", "pattern": "1b 5b", "direction": "to_device",
             "min_interval_s": 5, "enabled": False, "disabled_reason": "too slow"}], saved["options"]
        fields.update(opt_cr0_match="regex", opt_cr0_pattern="(a|a)*b")
        st, _h, out = b.post("/api/mappings/save", fields, htmx=True)
        assert st == 400 and "Content rule 1 (Panic): one search of a test text took longer " \
            "than 1 s" in out and 'value="(a|a)*b"' in out, out[:3000]
        fields.update(opt_cr0_pattern=r"^(\w+\s)*\w+$")   # warned about, taken
        st, h, out = b.post("/api/mappings/save", fields, htmx=True)
        notice = urllib.parse.unquote(h.get("X-Notice", ""))
        assert st == 200 and "a repeated group" in notice and '"kind": "warn"' in notice, \
            (st, notice)
        fields.update(opt_cr0_pattern="ok", opt_cr0_interval_s="soon")
        st, _h, out = b.post("/api/mappings/save", fields, htmx=True)
        assert st == 400 and "Content rule 1: notify at most every (s): enter a whole number" \
            in out, out[:3000]
        assert "Traceback" not in srv.output(), srv.output()[-3000:]
    print("REST and form: rules through POST / PATCH (refused with the reason), OpenAPI, "
          "/info, the Settings event, the form's section, its save and its errors  OK")


def main():
    try:
        test_split_reads()
        test_boundaries()
        test_line_cap()
        test_hex()
        test_directions()
    finally:
        WORKER.stop()
    test_regex_problems()
    test_probe()
    test_config()
    test_watcher()
    test_history_record()
    test_frozen_worker_entry()
    test_worker_verdicts()
    test_strike_scope()
    test_payloads()
    hook = serve(HTTPServer, Hook)
    smtp = serve(socketserver.ThreadingTCPServer, Smtp)
    try:
        asyncio.run(delivery(hook.server_address[1], smtp.server_address[1]))
    finally:
        hook.shutdown()
        smtp.shutdown()
    asyncio.run(budgets())
    test_upgrade()
    test_live()
    test_rest_and_form()
    print("\nPASS: notifications on traffic content")


if __name__ == "__main__":
    main()
