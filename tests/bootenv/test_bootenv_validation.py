"""The bootloader environment's pure parts, each refusal named (ser2netweb/bootenv/):

  * profile.py: every field's check with the path and the reason it names (objects,
    texts, numbers, flags, choices, name lists, the Linux folder, the custom templates,
    the variables as an object or a list, the secrets, a text instead of variables, the
    parameters, method C on a custom profile), the values of a run, the webhook body's
    parameters inside a JSON body's lists, the views;
  * section.py: config.json's section of the wrong shape, a default environment refused
    (not an object, unknown fields, a profile that can't run, a RAM address);
  * plan.py: what the earlier tests leave out (an address that is no number, a factory
    reset's "." variables and unknown size, a protected value already right, a custom
    profile's lines, Linux's leading blanks and long lines, a port that can't carry a
    binary transfer);
  * envtext.py: more than VARS_MAX variables; service.parse_rows_csv's refusals and
    bool_field;
  * seeded fuzz: parse_profile (refuses with SequenceError only; what it accepts is read
    back the same and shown without secrets), envtext (the import text read back as it
    was written; a difference applied gives the other side), make_plan (a plan without
    problems is verified by the environment it intends), parse_rows_csv and the
    printenv parser (no exception but the documented one).

Run: python3 tests/bootenv/test_bootenv_validation.py
"""
from __future__ import annotations

import os
import random
import string
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.bootenv import envtext, profile, section
from ser2netweb.bootenv.plan import UNDELETABLE, Probe, make_plan, resolve_addr, verify
from ser2netweb.bootenv.profile import REDACTED, parse_profile
from ser2netweb.bootenv.service import bool_field, parse_rows_csv
from ser2netweb.sequences.model import SequenceError


def refused(fn, *args, path=None, contains="", **kw):
    """`fn(*args)` raises SequenceError naming `path` and saying `contains`."""
    try:
        fn(*args, **kw)
    except SequenceError as e:
        assert path is None or e.path == path, (path, e.path, str(e))
        assert contains in e.message, (contains, e.message)
        return e
    raise AssertionError(f"{fn.__name__}{args!r} was not refused")


HOOK = "http://pdu.example/outlet/{outlet}"


def test_profile_fields():
    cases = [
        # (profile, path, a part of the reason)
        ("not an object", "profile", "must be a JSON object"),
        ({"options": "fast"}, "options", "must be a JSON object"),
        ({"options": {"autoboot": [1]}}, "options.autoboot", "must be a JSON object"),
        ({"options": {"reset": "dtr"}}, "options.reset", "must be a JSON object"),
        ({"options": {"linux": 5}}, "options.linux", "must be a JSON object"),
        ({"options": {"turbo": True}}, "options", "unknown fields: turbo"),
        ({"description": 5}, "description", "must be text"),
        ({"description": "x" * 501}, "description", "is longer than 500 characters"),
        ({"options": {"prompt": "=>\t"}}, "options.prompt", "can't hold control characters"),
        ({"options": {"prompt": "x" * 65}}, "options.prompt", "is longer than 64"),
        ({"options": {"timeout_s": 0}}, "options.timeout_s", "from 1 to 600"),
        ({"options": {"timeout_s": True}}, "options.timeout_s", "from 1 to 600"),
        ({"options": {"timeout_s": float("nan")}}, "options.timeout_s", "from 1 to 600"),
        ({"options": {"line_max": 31}}, "options.line_max", "from 32 to 65536"),
        ({"options": {"echo": "yes"}}, "options.echo", "must be true or false"),
        ({"options": {"save": 1}}, "options.save", "must be true or false"),
        ({"options": {"method": "D"}}, "options.method", "must be one of auto, A, B, C"),
        ({"options": {"protected": "serial#"}}, "options.protected", "at most 64 variable"),
        ({"options": {"protected": [""]}}, "options.protected", "at most 64 variable"),
        ({"options": {"volatile": ["a=b"]}}, "options.volatile", "at most 64 variable"),
        ({"options": {"volatile": ["a b"]}}, "options.volatile", "at most 64 variable"),
        ({"options": {"volatile": ["x"] * 65}}, "options.volatile", "at most 64 variable"),
        ({"options": {"volatile": ["x" * 129]}}, "options.volatile", "at most 64 variable"),
        ({"options": {"ram_addr": "nowhere"}}, "options.ram_addr", "must be a hex address"),
        ({"options": {"autoboot": {"key": "esc"}}}, "options.autoboot.key", "must be one of"),
        ({"options": {"autoboot": {"x": 1}}}, "options.autoboot", "unknown fields: x"),
        ({"options": {"reset": {"method": "kick"}}}, "options.reset.method", "must be one"),
        ({"options": {"reset": {"pulse_ms": 5}}}, "options.reset.pulse_ms", "from 10 to"),
        ({"options": {"reset": {"off_s": 301}}}, "options.reset.off_s", "from 0 to 300"),
        ({"options": {"reset": {"webhook_body": "{\"a\": {outlet}}"}}},
         "options.reset.webhook_body", "a JSON body must be valid JSON"),
        ({"options": {"reset": {"on_body": "[1,"}}}, "options.reset.on_body",
         "a JSON body must be valid JSON"),
        ({"options": {"reset": {"command": "reset; saveenv"}}}, "options.reset.command",
         "plain command"),
        ({"options": {"linux": {"tmp_dir": "tmp"}}}, "options.linux.tmp_dir",
         "an absolute path"),
        ({"options": {"linux": {"tmp_dir": "/my tmp"}}}, "options.linux.tmp_dir",
         "an absolute path"),
        ({"options": {"linux": {"tmp_dir": "/x'y"}}}, "options.linux.tmp_dir",
         "an absolute path"),
        ({"options": {"linux": {"user": 0}}}, "options.linux.user", "must be text"),
        ({"type": "custom", "custom": "x"}, "custom", "must be a JSON object"),
        ({"type": "custom", "custom": {"set": "setenv {name}"}}, "custom.set",
         "needs {name} and {value}"),
        ({"type": "custom", "custom": {"delete": "unset x"}}, "custom.delete", "needs {name}"),
        ({"type": "custom", "custom": {"read": ""}}, "custom.read",
         "needs the command that prints the variables"),
        ({"type": "custom", "custom": {"read_regex": "(.*)=(.*)"}}, "custom.read_regex",
         "needs the groups"),
        ({"type": "custom", "custom": {"quote": "both"}}, "custom.quote", "must be one of"),
        ({"type": "custom", "custom": {"errors": "Error"}}, "custom.errors",
         "at most 16 texts"),
        ({"type": "custom", "custom": {"errors": [""]}}, "custom.errors", "at most 16 texts"),
        ({"type": "custom", "custom": {"errors": ["e"] * 17}}, "custom.errors",
         "at most 16 texts"),
        ({"type": "custom", "options": {"method": "C"}}, "options.method",
         "a custom profile writes with its templates"),
        ({"custom": {"set": "x {name} {value}"}}, "custom", "only a custom profile has"),
        ({"type": "dos"}, "type", "must be one of uboot, custom"),
        ({"vars": "bootdelay=3"}, "vars", "must be an object of variables"),
        ({"vars": [{"name": "a", "value": "1"}, "b=2"]}, "vars[1]", "must be a JSON object"),
        ({"vars": {"a": 1}}, "vars.a", "must be text"),
        ({"vars": {"a": "x" * (64 * 1024 + 1)}}, "vars.a", "is longer than 65536"),
        ({"vars": {"a": "1\r"}}, "vars.a", "holds a line break"),
        ({"vars": {"-a": "1"}}, "vars.-a", "is no variable name that can be written"),
        ({"vars": {f"v{i}": "1" for i in range(4097)}}, "vars", "at most 4096 are allowed"),
        ({"text": 5}, "text", "an environment's text of at most 1024 KiB"),
        ({"text": "a=" + "x" * (1 << 20)}, "text", "an environment's text of at most"),
        ({"text": "a=1\nb=two\nlines\n"}, "text", "b has a value of several lines"),
        ({"params": {"name": "x"}}, "params", "at most 32 are allowed"),
        ({"params": [{"name": f"p{i}"} for i in range(33)]}, "params", "at most 32"),
        ({"params": [{"name": "x"}, {"name": "x"}]}, "params", "two parameters have the "
                                                               "same name"),
        ({"params": [{"name": "1x"}]}, "params[0].name", "must be a letter"),
        ({"credentials": "secret"}, "credentials", "must be a JSON object"),
        ({"credentials": {"token": "x"}}, "credentials", "unknown fields: token"),
        ({"credentials": {"stop_string": 5}}, "credentials.stop_string",
         "at most 1024 characters on one line"),
        ({"credentials": {"login_password": "a\nb"}}, "credentials.login_password",
         "on one line"),
        ({"credentials": {"webhook_header": "x" * 1025}}, "credentials.webhook_header",
         "at most 1024"),
        ({"credentials": {"webhook_header": "Bearer abc"}}, "credentials.webhook_header",
         "must be a header line"),
        ({"credentials": {"webhook_url": "ftp://pdu/x"}}, "credentials.webhook_url",
         "must be an http:// or https:// URL"),
        ({"credentials": {"webhook_on_url": "http://{host}/on"}}, "credentials.webhook_on_url",
         "needs a fixed host"),
        ({"credentials": {"webhook_off_url": "http:///off"}}, "credentials.webhook_off_url",
         "needs a fixed host"),
        ({"options": {"reset": {"method": "webhook"}}}, "credentials.webhook_url",
         "is needed for this webhook reset"),
        ({"options": {"reset": {"method": "webhook", "webhook_mode": "two_step"}},
          "credentials": {"webhook_off_url": HOOK}}, "credentials.webhook_on_url",
         "is needed for this webhook reset"),
        ({"name": "x", "extra": 1}, "profile", "unknown fields: extra"),
    ]
    for raw, path, why in cases:
        refused(parse_profile, raw, path=path, contains=why)
    # a nested profile names its parts under its own path
    e = refused(parse_profile, {"options": {"echo": 1}}, None, "lab")
    assert e.path == "lab.options.echo", e.path
    print(f"profile: {len(cases)} refusals, each naming its field  OK")


def test_profile_defaults_and_values():
    # None (or "") for a field: its default
    item, warnings = parse_profile({"description": None, "options": {
        "timeout_s": None, "echo": None, "method": "", "protected": None,
        "reset": {"method": None, "command": None}, "linux": {"tmp_dir": ""}}})
    o = item["options"]
    assert item["description"] == "" and o["timeout_s"] == 10 and o["echo"] is True, o
    assert o["method"] == "auto" and o["protected"] == profile.DEFAULT_PROTECTED, o
    assert o["reset"]["method"] == "none" and o["reset"]["command"] == "reset", o
    assert o["linux"]["tmp_dir"] == "/tmp" and warnings == [], (o, warnings)
    # the variables as a list of {name, value} (a value left out is "": a delete)
    item, _w = parse_profile({"vars": [{"name": "a", "value": "1"}, {"name": "b"}],
                              "options": {"protected": ["eth*addr", "eth*addr"]}})
    assert item["vars"] == {"a": "1", "b": ""}, item["vars"]
    assert item["options"]["protected"] == ["eth*addr"], item["options"]
    # an environment's text: its notes are the warnings; an unused parameter is said
    item, warnings = parse_profile({"text": "a=1\na=2\n", "params": [{"name": "p"}]})
    assert item["vars"] == {"a": "2"} and warnings[0].startswith("a is given twice"), warnings
    assert warnings[-1] == "parameters not used in any value: p", warnings
    # the parameters used in the webhook's URL and body count as used
    item, warnings = parse_profile({
        "params": [{"name": "outlet"}, {"name": "n"}],
        "options": {"reset": {"method": "webhook", "webhook_body": '{"o": ["{outlet}", 1]}'}},
        "credentials": {"webhook_url": "http://pdu/{n}"}})
    assert warnings == [], warnings
    # the values of a run
    refused(profile.resolve_values, item, ["1"], path="values",
            contains="must be an object of parameter values")
    refused(profile.resolve_values, item, {"outlet": "1", "zz": "2", "aa": "3"},
            path="values", contains="not a parameter of this profile: aa, zz")
    refused(profile.resolve_values, item, {"outlet": "1"}, path="values.n",
            contains="needs a value")
    assert profile.resolve_values(item, {"outlet": "1"}, partial=True) == {"outlet": "1"}
    # a JSON body: the parameters inside its strings, also in lists; numbers stay
    body = profile.webhook_body('{"o": ["{outlet}", 1, null, {"k": "{n}"}], "t": true}',
                                {"outlet": 'a"b', "n": "7"})
    assert body == '{"o": ["a\\"b", 1, null, {"k": "7"}], "t": true}', body
    try:
        profile.webhook_body('["{outlet}"]', {})
    except LookupError as e:
        assert "{outlet} has no value" in str(e)
    else:
        raise AssertionError("a parameter without a value was filled in")
    assert profile.webhook_body("o={outlet}&x=1", {"outlet": "a b&c"}) == "o=a+b%26c&x=1"
    try:
        profile.webhook_url("http://{h}/x", {"h": "evil"})
    except ValueError as e:
        assert "scheme or host" in str(e)
    else:
        raise AssertionError("a parameter in the host was filled in")
    # the views: secrets shown REDACTED when set; credentials_of has them
    item, _w = parse_profile({"credentials": {"stop_string": "s3cret", "webhook_header":
                                              "X-Key: k"}})
    shown = profile.view(item, "lab")
    assert shown["name"] == "lab" and shown["credentials"]["stop_string"] == REDACTED
    assert shown["credentials"]["login_password"] == "", shown["credentials"]
    assert profile.credentials_of(item)["stop_string"] == "s3cret"
    assert profile.credentials_of({}) == {}
    # REDACTED keeps the stored secret, "" clears it
    again, _w = parse_profile({"credentials": {"stop_string": REDACTED,
                                               "webhook_header": ""}}, item)
    assert again["credentials"]["stop_string"] == "s3cret"
    assert again["credentials"]["webhook_header"] == ""
    print("profile: defaults for None, variables as a list, a text's notes, the values of a "
          "run, JSON bodies, views  OK")


def test_section():
    notes: list[str] = []
    s = section.normalize({"profiles": ["x"], "mappings": "m1"}, notes)
    assert s == section.empty(), s
    assert notes == ["bootloader environment: bootenv.profiles is not an object, so it was "
                     "left out", "bootloader environment: bootenv.mappings is not an object, "
                     "so it was left out"], notes
    notes = []
    s = section.normalize({"reset_queue": {"in_flight": 99, "gap_s": 2}}, notes)
    assert s["reset_queue"] == {"in_flight": 1, "gap_s": 2.0, "wait_max_s": 300.0}, s
    assert "reset_queue.in_flight" in notes[0] and "the default is used there" in notes[0]
    assert section.to_raw(s) == {"reset_queue": {"in_flight": 1, "gap_s": 2.0,
                                                 "wait_max_s": 300.0}}
    assert section.to_raw({"reset_queue": {"in_flight": 1}}) == {}   # (the defaults)
    # a stored profile that can't be read is kept as it is
    broken = {"vars": {"a b": "1"}}
    assert section.normalized(broken) is broken and section.problem(broken)
    sec = {"profiles": {"base": {"vars": {"a": "{x}"}, "params": [{"name": "x"}]},
                        "broken": broken}}
    refused(section.parse_default, ["base"], sec, path="default",
            contains="must be a JSON object")
    refused(section.parse_default, ["base"], sec, "mappings.m1", path="mappings.m1")
    refused(section.parse_default, {"profile": "base", "colour": 1}, sec, path="default",
            contains="unknown fields: colour")
    refused(section.parse_default, {"profile": "broken"}, sec, path="profile",
            contains="this profile can't be used here: vars.a b")
    refused(section.parse_default, {"profile": 5}, sec, path="profile",
            contains="no profile has this name")
    for ram in ("0xZZ", "${", 7):
        refused(section.parse_default, {"profile": "base", "values": {"x": "1"},
                                        "ram_addr": ram}, sec, path="ram_addr",
                contains="must be a hex address")
    for expect in ({"serial#": "x" * 129}, {"serial#": "a\x1b"}, ["serial#"]):
        refused(section.parse_default, {"profile": "base", "values": {"x": "1"},
                                        "expect": expect}, sec, path="expect")
    d = section.parse_default({"profile": "base", "values": {"x": "1"},
                               "ram_addr": "${kernel_addr_r}"}, sec)
    assert d == {"profile": "base", "values": {"x": "1"}, "mode": "merge",
                 "ram_addr": "${kernel_addr_r}"}, d
    print("section: wrong shapes left out with a note, a default environment refused  OK")


def probe(**kw):
    base = dict(mode="uboot", commands=["env", "printenv", "setenv", "saveenv", "loady",
                                        "loadx", "crc32", "bdinfo", "reset"],
                env_import=True, env_default="-a", setenv_force=True, parser="hush",
                size=(200, 8000), dram=[(0x40000000, 0x20000000)], relocaddr=0x5FF00000,
                sp=0x5EE00000)
    base.update(kw)
    return Probe(**base)


def opts(**kw):
    o = profile.default_options()
    o.update(kw)
    return o


BOARD = {"bootdelay": "2", "loadaddr": "0x40200000", "ethaddr": "00:11:22:33:44:55",
         "serial#": "A1", ".hidden": "h", "multi": "one\ntwo"}
CUSTOM = profile.parse_custom({"set": "nv {name}={value}", "delete": "", "quote": "none",
                               "factory": ""})


def test_plan():
    # an address that is no number; ${var} of a variable the board lacks
    assert resolve_addr("${loadaddr}", {"loadaddr": "here"}) is None
    assert resolve_addr("$loadaddr", {"loadaddr": "0x100"}) == 0x100
    assert resolve_addr("0xZZ", {}) is None and resolve_addr("${nope}", {}) is None
    # a protected value that is already right is no change; ".name"s go with a factory
    # reset; a set over a multi-line value is said; the size after a factory is unknown
    pl = make_plan({"ethaddr": "00:11:22:33:44:55", "multi": "x"}, "factory", BOARD,
                   probe(size=None), opts(), multiline={"multi"})
    assert not pl.problems and "ethaddr" not in pl.protected_sets, pl.to_dict()
    assert any("starts with “.” (.hidden)" in w for w in pl.warnings), pl.warnings
    assert "multi: the board's value spans lines; it is replaced" in pl.warnings
    assert "the size of the default environment is not known before" in pl.warnings
    assert pl.intended is None and pl.restore == {"ethaddr": "00:11:22:33:44:55",
                                                  "serial#": "A1"}, pl.to_dict()
    # a custom profile: its set template writes the restore lines; no factory template
    pl = make_plan({"a": "1"}, "factory", BOARD, probe(mode="custom"), opts(),
                   custom=CUSTOM)
    assert ("unsupported", "the profile has no factory template") in pl.problems
    assert pl.restore_lines == [("ethaddr", "nv ethaddr=00:11:22:33:44:55"),
                                ("serial#", "nv serial#=A1")], pl.restore_lines
    # ... a line over the profile's limit, no delete template, not method A
    pl = make_plan({"long": "x" * 300, "bootdelay": ""}, "merge", BOARD, probe(), opts(),
                   custom=CUSTOM, method="A")
    probs = dict((t.split(":")[0], c) for c, t in pl.problems)
    assert pl.method == "B" and len(pl.problems) == 3, pl.problems
    assert ("unsupported", "a custom profile writes with its templates (method B)") \
        in pl.problems
    assert probs == {"a custom profile writes with its templates (method B)": "unsupported",
                     "long": "unescapable", "bootdelay": "unescapable"}, pl.problems
    assert any("longer than the profile's line limit" in t for _c, t in pl.problems)
    assert any("no delete template" in t for _c, t in pl.problems)
    # Linux (method C): leading blanks and a line longer than a terminal takes
    pl = make_plan({"a": " lead", "b": "y" * 4000, "c": "ok"}, "merge", {},
                   probe(mode="linux", fw_tools=True), opts())
    texts = [t for _c, t in pl.problems]
    assert pl.method == "C" and texts == [
        "a: fw_setenv drops a value's leading blanks",
        "b: the line is longer than a terminal takes"], texts
    # a port that can't carry a binary transfer: B, and why not A
    pl = make_plan({"a": "1"}, "merge", BOARD, probe(binary=False), opts(), method="A")
    assert pl.method == "A" and pl.problems == [
        ("unsupported", "method A: the serial port's settings lose bytes of a binary "
                        "transfer (XON/XOFF flow control or fewer than 8 data bits)")], pl.problems
    pl = make_plan({"a": "1"}, "merge", BOARD, probe(binary=False), opts())
    assert pl.method == "B" and not pl.problems and pl.ram_addr is None, pl.to_dict()
    print("plan: addresses, factory notes, custom lines, Linux limits, binary transfers  OK")


def test_envtext_and_csv():
    text = "".join(f"v{i}=1\n" for i in range(envtext.VARS_MAX + 3))
    env = envtext.parse(text)
    assert len(env.vars) == envtext.VARS_MAX, len(env.vars)
    assert env.notes == [f"more than {envtext.VARS_MAX} variables: the rest left out"]
    env = envtext.parse("junk line\n=x\n")
    assert env.vars == {} and env.notes == ["left out: 'junk line'", "left out: '=x'"]
    # the bulk CSV
    names = {"ip"}
    for text, why in (
            ("x" * (1024 * 1024 + 1), "is larger than 1024 KiB"),
            ("mapping\n" + "y" * (64 * 1024 + 1), "has a line longer than 65536"),
            # (a quoted field over several lines, past the csv module's field limit)
            ('mapping,ip\n"' + ("x" * 60000 + "\n") * 3, "is not CSV that can be read"),
            ("\n \n,,\n", "is empty: a header row"),
            ("ip\n1\n", "row 1: the header needs a column named"),
            ("mapping,ip,mac\nm1,1,2\n", "row 1: not a parameter: mac"),
            ("mapping,ip\nnope,1\n", "row 2: no mapping has the id or name 'nope'"),
            ("serial,ip\n,1\n", "row 2: no serial#"),
            ("serial#,ip\nS1,1\nS1,2\n", "row 3: the serial# 'S1' is listed twice")):
        refused(parse_rows_csv, text, names, lambda r: r if r.startswith("m") else None,
                path="csv", contains=why)
    # "serial" for "serial#"; a BOM, NULs and short rows; empty values left out
    targets, key = parse_rows_csv("\ufeffserial;ip\nS1;10.0.0.1\nS2\n", names, lambda r: r)
    assert key == "serial#" and targets[0].mapping == "" and targets[0].by_serial == {
        "S1": {"ip": "10.0.0.1"}, "S2": {}}, targets
    targets, key = parse_rows_csv("mapping,ip\nm\x001,\n", names, lambda r: r)
    assert key == "mapping" and [(t.mapping, t.values) for t in targets] == [("m1", {})]
    # bool_field: empty and None are "not given"
    for value, want in ((None, None), ("", None), (True, True), (False, False), ("1", True),
                        (" Yes ", True), ("on", True), ("OFF", False), ("no", False),
                        (0, False), (1, True)):
        assert bool_field(value) is want, (value, want)
    for value in ("maybe", "2", [], 2):
        try:
            bool_field(value)
        except ValueError:
            continue
        raise AssertionError(f"bool_field({value!r}) was taken")
    print("envtext's VARS_MAX, CSV refusals naming their row, bool_field  OK")


# ------------------------------------------------------------------ seeded fuzz
JUNK = [None, True, 0, -1, 3.5, float("inf"), "", " ", "x", "a\nb", "\x1b[0m", "{p}",
        "${loadaddr}", "x" * 600, [], [1], ["a"], {}, {"a": 1}, {"x": "y"}, REDACTED]


def _mutate(rng: random.Random, d: dict, depth: int = 0) -> dict:
    d = dict(d)
    key = rng.choice(sorted(d) + ["zzz"])
    if key in d and isinstance(d[key], dict) and depth < 2 and rng.random() < 0.6:
        d[key] = _mutate(rng, d[key], depth + 1)
    else:
        d[key] = rng.choice(JUNK)
    return d


BASE_PROFILE = {"type": "uboot", "description": "lab", "vars": {"bootdelay": "3",
                                                                "ipaddr": "{ip}"},
                "params": [{"name": "ip", "kind": "ipv4"}],
                "options": profile.default_options(),
                "credentials": {"stop_string": "s", "webhook_url": HOOK,
                                "webhook_header": "X-Key: k"}}


def test_fuzz_profiles():
    seed = int(os.environ.get("BOOTENV_FUZZ_SEED", "20261218"))
    rng = random.Random(seed)
    accepted = refused_n = 0
    for i in range(1500):
        raw = BASE_PROFILE
        for _ in range(rng.randint(1, 3)):
            raw = _mutate(rng, raw)
        try:
            item, warnings = parse_profile(raw)
        except SequenceError as e:
            refused_n += 1
            assert e.path and e.message, (seed, i, raw)
            continue
        except Exception as e:   # (a failure: say which input)
            raise AssertionError(f"seed {seed}, case {i}: {type(e).__name__}: {e}\n{raw!r}")
        accepted += 1
        again, _w = parse_profile(item, item)
        assert again == item, (seed, i, raw)
        shown = profile.view(item, "n")
        assert set(shown["credentials"].values()) <= {"", REDACTED}, (seed, i)
        assert all(isinstance(w, str) for w in warnings)
    assert accepted > 100 and refused_n > 100, (seed, accepted, refused_n)
    print(f"fuzz (seed {seed}): parse_profile refused {refused_n}, accepted {accepted} "
          "(read back the same, shown without secrets)  OK")


SAFE = string.ascii_letters + string.digits + "_.:/+@%,#-"
VALUE_CHARS = string.ascii_letters + string.digits + " \\=$;'\"{}\t#"


def _name(rng: random.Random) -> str:
    return rng.choice(string.ascii_letters) + "".join(
        rng.choice(SAFE) for _ in range(rng.randint(0, 8)))


def test_fuzz_envtext():
    seed = int(os.environ.get("BOOTENV_FUZZ_SEED", "20261218"))
    rng = random.Random(seed)
    for i in range(400):
        vars_ = {_name(rng): "".join(rng.choice(VALUE_CHARS) for _ in range(rng.randint(0, 20)))
                 for _ in range(rng.randint(0, 12))}
        # env import's text, read back as env export's: the same variables in order
        text = envtext.import_text(vars_).decode() + "Environment size: 1/2 bytes\n"
        env = envtext.parse(text, envtext.guess_format(text))
        assert env.vars == vars_ and list(env.vars) == list(vars_), (seed, i, vars_)
        assert env.size == (1, 2) and not env.multiline, (seed, i)
        # a difference applied to its first side gives the second
        other = {k: v for k, v in vars_.items() if rng.random() < 0.6}
        other.update({_name(rng): "n" for _ in range(rng.randint(0, 3))})
        for k in list(other)[:2]:
            other[k] = other[k] + "!"
        got = dict(vars_)
        for d in envtext.diff(vars_, other):
            if d["change"] == "removed":
                del got[d["name"]]
            else:
                assert got.get(d["name"]) == d["a"], (seed, i, d)
                got[d["name"]] = d["b"]
        assert got == other, (seed, i)
        # whatever comes from a board: parsed without an exception, names valid
        junk = "".join(rng.choice("ab=\\\n\r #\t\x00\x1bé") for _ in range(rng.randint(0, 80)))
        for fmt in ("printenv", "export"):
            env = envtext.parse(junk, fmt)
            assert all(envtext.valid_name(k) for k in env.vars), (seed, i, junk)
            assert env.unsafe <= set(env.vars) and env.multiline <= set(env.vars)
    print(f"fuzz (seed {seed}): import text read back, differences applied, junk parsed  OK")


def test_fuzz_plans():
    seed = int(os.environ.get("BOOTENV_FUZZ_SEED", "20261218"))
    rng = random.Random(seed)
    pool = ["bootdelay", "bootcmd", "ipaddr", "ethaddr", "eth1addr", "serial#", "ver",
            "stdout", "baudrate", "loadaddr", "kernel_addr_r", "a", "b", ".dot", "-bad"]
    values = ["", "1", "2", "0x40200000", "run x; run y", "it's", "a b", "${x}", "x\\y"]
    clean = 0
    for i in range(800):
        board = {n: rng.choice(values[1:]) for n in rng.sample(pool, rng.randint(0, 9))}
        wanted = {n: rng.choice(values) for n in rng.sample(pool[:-1], rng.randint(0, 6))}
        mode = rng.choice(("merge", "exact", "factory"))
        pr = probe(parser=rng.choice(("hush", "simple", "unknown")),
                   env_import=rng.random() < 0.7, binary=rng.random() < 0.8,
                   setenv_force=rng.random() < 0.5,
                   env_default=rng.choice(("-a", "-f", "")),
                   size=rng.choice((None, (100, 8000), (100, 60))),
                   commands=rng.choice((["loady", "crc32"], ["loadx"], [])))
        force = rng.random() < 0.3
        try:
            pl = make_plan(wanted, mode, board, pr, opts(), method=rng.choice(
                ("auto", "A", "B")), force=force, multiline={n for n in board
                                                            if rng.random() < 0.1})
        except Exception as e:
            raise AssertionError(f"seed {seed}, case {i}: {type(e).__name__}: {e}")
        assert pl.method in ("A", "B"), (seed, i, pl.to_dict())
        assert not set(pl.sets) & set(pl.deletes), (seed, i)
        for name in pl.deletes:
            assert name not in UNDELETABLE or name in wanted, (seed, i, name)
        if pl.problems or mode == "factory":
            continue
        clean += 1
        # the environment the plan intends is what its read-back accepts
        assert pl.intended is not None
        assert verify(pl, pl.intended) == [], (seed, i, wanted, board, pl.to_dict())
        if pl.method == "A":
            assert pl.ram_addr is not None and pl.import_data, (seed, i)
    assert clean > 100, (seed, clean)
    print(f"fuzz (seed {seed}): {clean} plans without problems verified by what they "
          "intend  OK")


def test_fuzz_csv():
    seed = int(os.environ.get("BOOTENV_FUZZ_SEED", "20261218"))
    rng = random.Random(seed)
    alphabet = ["mapping", "serial#", "serial", "ip", "m1", "m2", "S1", ",", ";", "\t",
                "\n", "\r\n", '"', '""', "\ufeff", "\x00", " ", "10.0.0.1", "x"]
    kinds = {"ok": 0, "refused": 0}
    for i in range(1500):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 25)))
        try:
            targets, key = parse_rows_csv(text, {"ip"}, lambda r: r if r in ("m1", "m2")
                                          else None)
        except SequenceError as e:
            kinds["refused"] += 1
            assert e.path == "csv", (seed, i, text)
            continue
        except Exception as e:
            raise AssertionError(f"seed {seed}, case {i}: {type(e).__name__}: {e} {text!r}")
        kinds["ok"] += 1
        assert key in ("mapping", "serial#"), (seed, i)
        if key == "mapping":
            assert all(t.mapping in ("m1", "m2") and set(t.values) <= {"ip"}
                       for t in targets), (seed, i, text)
        else:
            assert len(targets) == 1 and targets[0].by_serial is not None, (seed, i)
    assert kinds["ok"] > 20 and kinds["refused"] > 100, (seed, kinds)
    print(f"fuzz (seed {seed}): parse_rows_csv {kinds}  OK")


def main():
    test_profile_fields()
    test_profile_defaults_and_values()
    test_section()
    test_plan()
    test_envtext_and_csv()
    test_fuzz_profiles()
    test_fuzz_envtext()
    test_fuzz_plans()
    test_fuzz_csv()
    print("\nPASS: the bootloader environment's refusals, and its fuzz")


if __name__ == "__main__":
    main()
