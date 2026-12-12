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

Run: python3 tests/test_content_alerts.py
"""
from __future__ import annotations

import asyncio
import copy
import email
import email.policy
import glob
import json
import os
import re
import signal
import socketserver
import tempfile
import time
import urllib.parse
import urllib.request
from http.server import HTTPServer
from types import SimpleNamespace

from _server import ROOT, Browser, Server, free_port
from test_notifications import MAILS, RECEIVED, Hook, Smtp, serve

from ser2netweb import contentrules, contentwatch, contentworker, live, notify
from ser2netweb.config import (
    NOTIFY_DEFAULT_EVENTS, NOTIFY_EVENTS, AdminUI, AppConfig, ConfigError, ConfigStore,
    ContentRule, MappingConfig, NotificationSettings,
)
from ser2netweb.contentrules import FROM_DEVICE, TO_DEVICE, BytesMatcher, LineMatcher
from ser2netweb.contentwatch import ContentMatch, ContentWatch
from ser2netweb.state import AppState
from ser2netweb.web import auth
from ser2netweb.web.api import openapi_spec

TR = json.load(open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8"))
PW = "content-alerts-pass-1"
TOKEN = "s2n_content-alerts-operator-token"


def line_matcher(pattern: str, sides=(FROM_DEVICE,), regex=True) -> LineMatcher:
    return LineMatcher(contentrules.regex_spans(re.compile(pattern)) if regex
                       else contentrules.literal_spans(pattern), sides)


# ------------------------------------------------------------------------------ matching
def test_split_reads():
    m = line_matcher("ALARM", regex=False)
    hits = [m.feed(FROM_DEVICE, part) for part in ("temp 41 AL", "AR", "M 3")]
    assert hits[:2] == [None, None] and hits[2] == contentrules.Hit("temp 41 ALARM 3", 1), hits
    assert m.feed(FROM_DEVICE, " still the same line") is None, "a match is reported once"
    hit = m.feed(FROM_DEVICE, "\r\nALARM again\nok\rALARM")
    assert hit == contentrules.Hit("ALARM again", 2), hit
    r = line_matcher(r"^TEMP=(\d+)C$")
    assert r.feed(FROM_DEVICE, "xTEMP=1C\nTEM") is None, "^ is the line's start"
    assert r.feed(FROM_DEVICE, "P=99C\r\n") == contentrules.Hit("TEMP=99C", 1)
    # the console encoding decodes the text (a decoder per direction, split characters too)
    dec = contentrules.decoder("cp857")
    t = line_matcher("SICAKLIK YÜKSEK", regex=False)
    data = "SICAKLIK YÜKSEK\n".encode("cp857")
    assert t.feed(FROM_DEVICE, dec.decode(data[:11])) is None
    assert t.feed(FROM_DEVICE, dec.decode(data[11:])).excerpt == "SICAKLIK YÜKSEK"
    u = line_matcher("çalışma", regex=False)
    dec = contentrules.decoder("utf-8")
    raw = "durum: çalışma\n".encode()
    parts = [dec.decode(raw[i:i + 1]) for i in range(len(raw))]   # one byte a read
    assert sum(1 for p in parts if u.feed(FROM_DEVICE, p)) == 1
    # an excerpt: printable, at most EXCERPT_CHARS of the line around the match
    long = "x" * 500 + "\x1bALARM" + "y" * 500
    ex = line_matcher("ALARM", regex=False).feed(FROM_DEVICE, long).excerpt
    assert ex.startswith("…") and ex.endswith("…") and "\\x1bALARM" in ex and "\x1b" not in ex
    assert len(ex) <= contentrules.EXCERPT_CHARS + 6, len(ex)
    print("text and regex: split over reads found once per line, again on a new line (CR / LF), "
          "^ and $ per line, the console encoding, printable excerpts  OK")


class Spy:
    """A regular expression's spans that remember how long the texts searched were."""

    def __init__(self, pattern: str) -> None:
        self.spans = contentrules.regex_spans(re.compile(pattern))
        self.lengths: list[int] = []

    def __call__(self, subject: str, pos: int = 0):
        self.lengths.append(len(subject) - pos)
        return self.spans(subject, pos)


def test_line_cap():
    spy = Spy(r"NEEDLE-\d+")
    m = LineMatcher(spy, (FROM_DEVICE,))
    found = []
    stream = ("a" * 6000 + "NEEDLE-1" + "b" * 5000 + "NEEDLE-2" + "c" * 9000)
    for i in range(0, len(stream), 700):   # a stream without line ends, 700 characters a read
        hit = m.feed(FROM_DEVICE, stream[i:i + 700])
        if hit:
            found.append(hit.excerpt)
    assert len(found) == 2 and "NEEDLE-1" in found[0] and "NEEDLE-2" in found[1], found
    assert max(spy.lengths) <= contentrules.LINE_MAX + 1, max(spy.lengths)
    # one large read: searched in windows STEP apart, none longer than LINE_MAX
    spy2 = Spy(r"NEEDLE-\d+")
    m2 = LineMatcher(spy2, (FROM_DEVICE,))
    hit = m2.feed(FROM_DEVICE, stream)
    assert hit is not None and hit.matches == 2, hit
    assert max(spy2.lengths) <= contentrules.LINE_MAX + 1, max(spy2.lengths)
    assert len(spy2.lengths) <= len(stream) // contentrules.STEP + 2, len(spy2.lengths)
    # a match across a window's edge (up to LINE_MAX - STEP characters) is found
    edge = "z" * (contentrules.STEP - 3) + "NEEDLE-77" + "z" * 9000
    for m3 in (line_matcher(r"NEEDLE-\d+"), line_matcher("NEEDLE-77", regex=False)):
        hit = m3.feed(FROM_DEVICE, edge)
        assert hit is not None and "NEEDLE-77" in hit.excerpt, hit
    # text and hex rules (in the server process) take time in proportion to the traffic:
    # four times the traffic, at most about four times the time, also with the worst
    # input for the search (a near miss at every position)
    for make, unit in ((lambda: line_matcher("a" * 255 + "b", regex=False), "a" * 4000),
                       (lambda: BytesMatcher(b"\x00" * 63 + b"\x01", (FROM_DEVICE,)),
                        b"\x00" * 4000)):
        took = []
        for times in (8, 32):
            m4 = make()
            begun = time.perf_counter()
            for _ in range(times):
                m4.feed(FROM_DEVICE, unit)
            took.append(time.perf_counter() - begun)
        assert took[1] < took[0] * 8 + 0.05, took
    # where a long line was cut, ^ is no line start
    a = line_matcher("^START")
    assert a.feed(FROM_DEVICE, "q" * (contentrules.LINE_MAX + 10)) is None
    assert a.feed(FROM_DEVICE, "START") is None, "^ matched where the line was cut"
    assert a.feed(FROM_DEVICE, "\nSTART") is not None
    print(f"a line longer than {contentrules.LINE_MAX}: searched in windows of at most that "
          "many characters, every match found, ^ not where it was cut  OK")


def test_hex():
    h = BytesMatcher(contentrules.parse_hex("02 FF 10"), (FROM_DEVICE,))
    assert h.feed(FROM_DEVICE, b"\x00\x01\x02") is None
    hit = h.feed(FROM_DEVICE, b"\xff\x10\x03")
    assert hit == contentrules.Hit("00 01 [02 FF 10] 03", 1), hit
    assert h.feed(FROM_DEVICE, b"\x02\xff\x10\x02\xff\x10").matches == 2
    aa = BytesMatcher(b"AA", (FROM_DEVICE,))
    counts = [(aa.feed(FROM_DEVICE, part) or contentrules.Hit("", 0)).matches
              for part in (b"AA", b"A", b"A", b"xAAA")]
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
    ex = BytesMatcher(b"\xde\xad", (FROM_DEVICE,)).feed(FROM_DEVICE, long).excerpt
    assert ex.startswith("… 18 19") and "[DE AD] 00 01" in ex and ex.endswith("0F"), ex
    print("hex: found split over reads, each occurrence once, \"02 FF 10\" / 02:ff:10 / 0x02 / "
          "02ff10, an excerpt with the bytes around it  OK")


def test_directions():
    rx = contentrules.matcher("text", "BOOT", "from_device")
    tx = contentrules.matcher("text", "BOOT", "to_device")
    both = contentrules.matcher("hex", "42 4F 4F 54", "both")
    assert rx.feed(TO_DEVICE, "BOOT\n") is None and rx.feed(FROM_DEVICE, "BOOT\n")
    assert tx.feed(FROM_DEVICE, "BOOT\n") is None and tx.feed(TO_DEVICE, "BOOT\n")
    assert both.feed(FROM_DEVICE, b"BOOT") and both.feed(TO_DEVICE, b"BOOT")
    # a pattern split between the directions is no match
    assert both.feed(FROM_DEVICE, b"BO") is None and both.feed(TO_DEVICE, b"OT") is None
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
    """An edit runs each new pattern over test texts in a worker of its own: one that takes
    longer than the limit there is refused, a warned-about shape that doesn't is taken."""
    prober = contentworker.Prober()
    pats = [r"(a+)+$", r".*a.*b", r"^(\w+\s)*\w+$", r"TEMP=(\d+)"]
    begun = time.monotonic()
    slow = prober.slow(pats)
    took = time.monotonic() - begun
    assert set(slow) == {r"(a+)+$", r".*a.*b"}, slow
    assert contentrules.regex_warning(r"^(\w+\s)*\w+$"), "warned about, but not slow"
    begun = time.monotonic()
    assert prober.slow(pats) == slow and time.monotonic() - begun < 0.05, "kept per pattern"
    m = mapping([{"match": "regex", "pattern": r"(a+)+$"},
                 {"name": "Words", "match": "regex", "pattern": r"^(\w+\s)*\w+$"},
                 {"match": "regex", "pattern": r"(a|a)*b", "enabled": False}])
    assert refused(m) == "", "the edit's own rules refuse none of them"
    warnings = m.input_warnings()
    assert len(warnings) == 2 and warnings[0].startswith("Content rule 1: a repeated group") \
        and warnings[1].startswith("Content rule 2 (Words): a repeated group") and \
        "the rule is switched off)." in warnings[1], warnings
    from ser2netweb.web.routes import ops
    try:
        asyncio.run(ops.check_content_rules(m))
    except ConfigError as e:
        assert str(e).startswith("Content rule 1: its search took longer than 100 ms on a "
                                 "test text"), str(e)
    else:
        raise AssertionError("(a+)+$ taken")
    del m.options.content_rules[0]
    asyncio.run(ops.check_content_rules(m))   # (the disabled (a|a)*b is not tried)
    print(f"edit-time probe: (a+)+$ and .*a.*b took too long on the test texts ({took:.1f} s "
          "for four patterns) and are refused, ^(\\w+\\s)*\\w+$ is only warned about; a "
          "disabled rule is not tried; the answers are kept per pattern  OK")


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
    seen: list[ContentMatch] = []
    remove = cw.add_recorder(seen.append)
    cw.add_recorder(lambda match: 1 / 0)
    await cw.start()
    try:
        runner = st.runners[m.id]
        assert len(runner.monitors) == 1, "a monitor on the mapping's runner"
        assert any("content rule 4 (broken) is not used: not a valid regular expression" in ln
                   for ln in st.logs), st.logs
        runner.send(FROM_DEVICE, b"boot ok\r\nALARM ")
        runner.send(FROM_DEVICE, b"17 high\r\n")
        assert await until(lambda: seen), "no report"
        first = seen[0]
        assert (first.mapping_id, first.mapping, first.rule_index, first.rule, first.match,
                first.direction, first.excerpt, first.excerpt_format, first.more_matches,
                first.node) == (m.id, "line", 0, "Alarm", "regex", "from_device",
                                "ALARM 17 high", "text", 0, "bench-7"), first
        assert abs(first.time_ns / 1e9 - time.time()) < 5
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
        # the rule's interval: the next matches are counted, the next report says so
        runner.send(FROM_DEVICE, b"ALARM 18\nALARM 19\nALARM 20\n")
        await asyncio.sleep(0.4)
        assert len(seen) == 1, "held back by the rule's interval"
        now[0] += 61
        runner.send(FROM_DEVICE, b"ALARM 21\n")
        assert await until(lambda: len(seen) == 2)
        assert seen[1].more_matches == 3 and seen[1].excerpt == "ALARM 21", seen[1]
        assert "\n(3 more matches since the last notification)" in seen[1].detail()
        # the other direction: the hex rule (its own interval, 1 s); disabled rules are not run
        runner.send(TO_DEVICE, b"\x1b[2J ALARM 99\n")
        assert await until(lambda: len(seen) == 3)
        assert (seen[2].rule, seen[2].match, seen[2].direction, seen[2].excerpt,
                seen[2].excerpt_format) == ("1B 5B", "hex", "to_device", "[1B 5B] 32 4A 20 41 4C 41 "
                                            "52 4D 20 39 39 0A", "hex"), seen[2]
        # a new runner (the mapping restarted): the monitor follows it
        runner.stop()
        st.runners[m.id] = new = Runner()
        cw.check()
        assert len(new.monitors) == 1 and not runner.monitors
        now[0] += 61
        new.send(FROM_DEVICE, b"ALARM 5\n")
        assert await until(lambda: len(seen) == 4) and seen[3].excerpt == "ALARM 5"
        # a change of the rules (live config): applies at the next check; a disabled
        # mapping is not watched
        m.options.content_rules = [ContentRule(name="Fault", pattern="FAULT",
                                               min_interval_s=1)]
        cw.check()
        new.send(FROM_DEVICE, b"ALARM 6\nFAULT 1\n")
        assert await until(lambda: len(seen) == 5) and seen[4].rule == "Fault", seen[-1]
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
          "the payload) and recorded; the rule's interval holds the next ones and the next "
          "report counts them; a new runner, a change of the rules, a disabled mapping, an "
          "unusable rule (logged), a recorder that fails or is taken off  OK")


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
# ended after KILL_S
TIMER = hasattr(signal, "setitimer")
STOPPED = "one search took" if TIMER else "one search gave no answer within"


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
    seen: list[ContentMatch] = []
    cw.add_recorder(seen.append)
    tap_bytes, kill_s = contentwatch.TAP_BYTES, contentworker.KILL_S
    try:
        await cw.start()
        runner = st.runners[m.id]
        lag = LoopLag()
        begun = time.monotonic()
        runner.send(FROM_DEVICE, CATASTROPHIC + b"ALARM 1 OK\n")
        assert await until(lambda: any("content rule 1 (slow) was switched off: " + STOPPED
                                       in ln for ln in st.logs), 10), st.logs
        took = time.monotonic() - begun
        assert await until(lambda: {s.rule for s in seen} >= {"alarm", "fast"}), seen
        worst = lag.stop()
        assert worst < 0.25, f"the event loop was held up {worst:.2f} s"
        rule = m.options.content_rules[0]
        assert rule.enabled is False and STOPPED in rule.disabled_reason, rule
        assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d ", rule.disabled_reason), rule
        off = [e for e in st.notifier.emitted if e[0] == "content_rule_off"]
        assert len(off) == 1 and off[0][4]["extra"]["rule"] == "slow" and \
            off[0][4]["extra"]["pattern"] == "(a+)+$" and STOPPED in off[0][3], off
        assert cw.worker.starts == (1 if TIMER else 2), "a restart only after a kill"
        print(f"watcher: (a+)+$ stopped by the worker ({'its CPU timer' if TIMER else 'a kill'}) "
              f"in {took:.2f} s, written "
              f"disabled with the reason, notified (content_rule_off); the other rules "
              f"matched; the event loop was held up {worst * 1000:.0f} ms at most  OK")
        # where the timer can't stop it (Windows): no answer within KILL_S ends the process,
        # it is started afresh, and the rules after the stuck one run there
        cw.worker.interrupt = False
        contentworker.KILL_S = 0.5
        m.options.content_rules.insert(0, ContentRule(name="stuck", match="regex",
                                                      pattern="(x+)+$", min_interval_s=1))
        cw.check()
        await asyncio.sleep(1.1)   # (the rules' interval since their last report)
        n = len(seen)
        lag, starts = LoopLag(), cw.worker.starts
        runner.send(FROM_DEVICE, b"x" * 40 + b"y\nALARM 2 OK\n")
        assert await until(lambda: any("content rule 1 (stuck) was switched off: one search "
                                       "gave no answer within 0.5 s" in ln
                                       for ln in st.logs), 10), st.logs
        assert await until(lambda: {s.rule for s in seen[n:]} >= {"alarm", "fast"}), seen[n:]
        worst = lag.stop()
        assert worst < 0.25, f"the event loop was held up {worst:.2f} s"
        assert cw.worker.starts == starts + 1 and m.options.content_rules[0].enabled is False
        assert [s.excerpt for s in seen[n:] if s.rule == "alarm"] == ["ALARM 2 OK"]
        print("watcher: a search the timer can't stop: the process is ended after KILL_S and "
              "started afresh, the stuck rule is written disabled, the rules after it in the "
              "batch matched  OK")
        cw.worker.interrupt = True
        # the rules that are off stay off; the others go on
        await asyncio.sleep(1.1)
        n = len(seen)
        runner.send(FROM_DEVICE, CATASTROPHIC + b"ALARM 3 OK\n")
        assert await until(lambda: {s.rule for s in seen[n:]} >= {"alarm", "fast"})
        assert {s.rule for s in seen[n:]} == {"alarm", "fast"}
        # more traffic than the thread may hold: left out, counted, logged, and no match
        # made of the bytes on either side of the gap
        contentwatch.TAP_BYTES = 8
        cw._ready.clear()
        await asyncio.sleep(1.2)
        n = len(seen)
        runner.send(FROM_DEVICE, b"O")
        runner.send(FROM_DEVICE, b"0123456789")
        runner.send(FROM_DEVICE, b"K")
        assert await until(lambda: any("byte(s) of traffic were not looked at" in ln
                                       for ln in st.logs)), st.logs
        await asyncio.sleep(0.3)
        assert len(seen) == n, "a match across a gap"
        # no regular expression rule left: the worker's process ends
        m.options.content_rules = [ContentRule(pattern="OK")]
        cw.check()
        assert await until(lambda: not cw.worker.running), "the worker still runs"
    finally:
        contentwatch.TAP_BYTES, contentworker.KILL_S = tap_bytes, kill_s
        await cw.stop()
    assert not cw.worker.running
    print("watcher: rules that are off stay off; a gap in the traffic is logged and nothing "
          "is matched across it; the worker's process ends with the last regex rule  OK")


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
    # the command line and environment of a frozen build's worker: itself with WORKER_ARG,
    # its PyInstaller variables kept (the child runs from the bundle the parent unpacked)
    # and nothing of the server's own
    import sys as _sys
    environ = {"PATH": "/usr/bin", "TEMP": "/tmp", "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEIx1",
               "_PYI_ARCHIVE_FILE": "/opt/s2n/ser2netweb", "_PYI_PARENT_PROCESS_LEVEL": "1",
               "_MEIPASS2": "/tmp/_MEIx1", "PYINSTALLER_RESET_ENVIRONMENT": "1",
               "SER2NETWEB_ADMIN_PASSWORD": "secret", "PYTHONPATH": "/elsewhere"}
    frozen = {k: v for k, v in environ.items()
              if k not in ("PYINSTALLER_RESET_ENVIRONMENT", "SER2NETWEB_ADMIN_PASSWORD",
                           "PYTHONPATH")}
    assert not getattr(_sys, "frozen", False)
    assert contentworker.child_env(environ) == {"PATH": "/usr/bin", "TEMP": "/tmp"}, \
        "not frozen: no bootloader variables"
    was = (getattr(_sys, "frozen", None), _sys.executable)
    _sys.frozen, _sys.executable = True, "/opt/s2n/ser2netweb"   # type: ignore[attr-defined]
    try:
        assert contentworker.worker_command() == ["/opt/s2n/ser2netweb",
                                                  "--content-regex-worker"]
        assert contentworker.child_env(environ) == frozen, contentworker.child_env(environ)
        assert "_MEIPASSX" not in contentworker.child_env({"_MEIPASSX": "1"})
    finally:
        if was[0] is None:
            del _sys.frozen
        else:
            _sys.frozen = was[0]
        _sys.executable = was[1]
    # an idle worker is stopped through its stdin (it exits by itself, status 0); a stuck
    # one is killed at once
    w = contentworker.RegexWorker(lambda msg: None)
    assert w.run(0, "ALARM 1\n", [contentworker.Rule("k", r"ALARM (\d+)", "from_device")]
                 )[0].hit is not None
    w.stop()
    assert w.ended == 0 and not w.running, w.ended
    w.interrupt, kill_s = False, contentworker.KILL_S
    contentworker.KILL_S = 0.5
    try:
        res = w.run(0, "a" * 40 + "b\n", [contentworker.Rule("x", "(a+)+$", "from_device")])
    finally:
        contentworker.KILL_S = kill_s
    assert "no answer within 0.5 s" in res[0].off and w.ended not in (0, None), (res, w.ended)
    w.stop()
    print("a frozen build's regex process reaches worker_main; its command line and "
          "environment (PyInstaller variables kept, nothing else of the server's); an idle "
          "worker exits through its stdin, a stuck one is killed  OK")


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
        assert await until(lambda: st.notifier.emitted), st.logs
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
    asyncio.run(watcher_masked())
    asyncio.run(watcher_limits())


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
    assert "traffic content matched" in blocks[0]["text"] and "TEMP=98" in blocks[1]["text"]
    for fmt in ("slack", "discord", "telegram", "teams", "json"):
        notify.webhook_body(fmt, "content_match", "PLC-1", MATCH.detail(), "1", extra={})
    assert "content_match" in NOTIFY_EVENTS and "content_match" not in NOTIFY_DEFAULT_EVENTS
    assert notify.title("content_match") == "traffic content matched"
    assert NotificationSettings.from_dict({"events": ["content_match"]}).events == ["content_match"]
    print("payloads: JSON (mapping id and name, rule, direction, time, excerpt, node, the "
          "matches held back), Slack escaped (no ping), Discord, Telegram, Teams  OK")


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
    worker = asyncio.create_task(n._worker())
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


# ------------------------------------------------------------------------------ upgrade
def test_upgrade():
    fixtures = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "fixtures",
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
        assert again.load_notes == [], again.load_notes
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
        def on_disk() -> list:
            return json.load(open(store.path, encoding="utf-8"))["mappings"][0]["options"].get(
                "content_rules")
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
        cw.check()
        runner.send(FROM_DEVICE, CATASTROPHIC)
        assert await until(lambda: on_disk()[1]["enabled"] is False, 10), on_disk()
        assert STOPPED in on_disk()[1]["disabled_reason"], on_disk()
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
              "mappings": []}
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
            "content_rules": [{"match": "regex", "pattern": ".*a.*b"}]}})
        assert st == 400 and "Content rule 1: its search took longer than 100 ms on a test " \
            "text" in json.dumps(doc), (st, doc)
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
            "sends an excerpt of the traffic" in page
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
        assert st == 400 and "Content rule 1 (Panic): its search took longer than 100 ms" \
            in out and 'value="(a|a)*b"' in out, out[:3000]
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
    test_split_reads()
    test_line_cap()
    test_hex()
    test_directions()
    test_regex_problems()
    test_probe()
    test_config()
    test_watcher()
    test_frozen_worker_entry()
    test_payloads()
    hook = serve(HTTPServer, Hook)
    smtp = serve(socketserver.ThreadingTCPServer, Smtp)
    try:
        asyncio.run(delivery(hook.server_address[1], smtp.server_address[1]))
    finally:
        hook.shutdown()
        smtp.shutdown()
    test_upgrade()
    test_live()
    test_rest_and_form()
    print("\nPASS: notifications on traffic content")


if __name__ == "__main__":
    main()
