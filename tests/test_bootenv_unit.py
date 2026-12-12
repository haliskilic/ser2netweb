"""The bootloader environment's pure parts (ser2netweb/bootenv/): no device, no server.

  * envtext: printenv / fw_printenv / `env export -t` parsed (the "Environment size"
    line, values over several lines, CRLF, comments, a name given twice, the export
    escapes), the text `env import -t` reads (backslashes escaped), CRC32 and POSIX
    cksum, differences;
  * escape: setenv lines for hush (single quotes keep $ ; and blanks) and the simple
    parser (blanks in a row, a trailing backslash, more than 16 words refused), a single
    quote refused for both, the console's line limit, odd names, -f;
  * profile: validation with the wrong part named, ${loadaddr} is no parameter, values
    filled in, the credentials (REDACTED keeps, "" clears, views never show them), the
    custom templates, an environment's text read into a profile;
  * plan: the method chosen from what the probe found (A with env import, loady and a
    safe RAM address; B without env import or loady; a value B can't write refused when A
    can't be used; C on Linux; B for a custom profile), the pre-checks (overflow, the
    board's identity, the RAM address outside DRAM or too close to U-Boot), protected and
    write-once variables (kept with a warning, a first set, forced), exact (the others
    deleted, protected and volatile kept), factory (env default -a, -f only forced), the
    read-back's comparison;
  * section: config.json's bootenv section normalized, pruned, a default environment
    checked.

Run: python3 tests/test_bootenv_unit.py
"""
from __future__ import annotations

import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.bootenv import envtext, escape, plan, profile, section
from ser2netweb.bootenv.escape import Unescapable
from ser2netweb.bootenv.plan import Probe, make_plan
from ser2netweb.config import AppConfig
from ser2netweb.sequences.model import SequenceError


def raises(fn, *args, contains="", exc=Exception, **kw):
    try:
        fn(*args, **kw)
    except exc as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{fn.__name__} did not raise")


def test_envtext():
    text = ("arch=arm\r\nbaudrate=115200\r\nbootcmd=run a; run b\r\nmulti=line one\r\n"
            "line two\r\nempty=\r\n# a comment\r\n\r\nEnvironment size: 1234/131068 bytes\r\n")
    env = envtext.parse(text)
    assert env.vars == {"arch": "arm", "baudrate": "115200", "bootcmd": "run a; run b",
                        "multi": "line one\nline two", "empty": ""}, env.vars
    assert env.size == (1234, 131068) and env.multiline == {"multi"}
    env = envtext.parse("\ufeffa=1\na=2\n")
    assert env.vars == {"a": "2"} and "given twice" in env.notes[0]
    env = envtext.parse("x=a\\\\b\nml=one\\\ntwo\ny=\\=z\n", "export")
    assert env.vars == {"x": "a\\b", "ml": "one\ntwo", "y": "=z"}, env.vars
    assert env.multiline == {"ml"}
    # import text: backslashes escaped (env import reads escapes); empty deletes
    data = envtext.import_text({"a": "1", "p": "c:\\x", "gone": ""})
    assert data == b"a=1\np=c:\\\\x\ngone=\n", data
    assert envtext.crc32(b"hello") == 0x3610A686
    assert envtext.posix_cksum(b"hello\n") == 3015617425
    assert envtext.posix_cksum(b"") == 4294967295
    assert envtext.fw_script({"a": "1 2", "b": ""}, ["c"]) == "a 1 2\nb\nc\n"
    assert envtext.env_bytes({"ab": "cd"}) == 6
    d = envtext.diff({"a": "1", "b": "2", "ver": "x"}, {"a": "1", "b": "3", "c": "4"},
                     ignore=["ver"])
    assert d == [{"name": "b", "change": "changed", "a": "2", "b": "3"},
                 {"name": "c", "change": "added", "a": None, "b": "4"}], d
    d = envtext.diff({"a": "1", "z": "9"}, {"a": "1"})
    assert d == [{"name": "z", "change": "removed", "a": "9", "b": None}]
    assert envtext.matches("eth1addr", ["eth*addr"]) and not envtext.matches("x", ["eth*addr"])
    assert envtext.valid_name("serial#") and not envtext.valid_name("a b") \
        and not envtext.valid_name("a=b") and not envtext.valid_name("")
    print("envtext: printenv / export parsed, import text escaped, CRC32, cksum, diff  OK")


def test_escape():
    line = escape.setenv_line
    assert line("bootargs", "console=ttyS0 root=/dev/mmcblk0p2 rw", "hush") == \
        "setenv bootargs 'console=ttyS0 root=/dev/mmcblk0p2 rw'"
    assert line("bootcmd", "run a; bootm ${loadaddr}", "hush") == \
        "setenv bootcmd 'run a; bootm ${loadaddr}'"
    assert line("x", "a  b\tc ", "hush") == "setenv x 'a  b\tc '"
    assert line("x", "", "hush") == "setenv x"
    assert line("ethaddr", "00:11:22:33:44:55", "hush", force=True) == \
        "setenv -f ethaddr '00:11:22:33:44:55'"
    assert line("serial#", "A1", "simple") == "setenv serial# 'A1'"
    raises(line, "x", "it's", "hush", contains="single quote", exc=Unescapable)
    raises(line, "x", "it's", "simple", contains="single quote", exc=Unescapable)
    raises(line, "x", "a  b", "simple", contains="blanks", exc=Unescapable)
    raises(line, "x", " a", "simple", contains="blanks", exc=Unescapable)
    raises(line, "x", "a\\", "simple", contains="backslash", exc=Unescapable)
    raises(line, "x", " ".join(["w"] * 15), "simple", contains="words", exc=Unescapable)
    assert line("x", " ".join(["w"] * 14), "simple")
    # an unknown parser gets the simple parser's (stricter) rules
    raises(line, "x", "a  b", "unknown", exc=Unescapable)
    raises(line, "x", "v" * 300, "hush", contains="more than the console takes", exc=Unescapable)
    assert line("x", "v" * 300, "hush", line_max=1024)
    raises(line, "a;b", "1", "hush", contains="name", exc=Unescapable)
    raises(line, "x", "a\nb", "hush", contains="line break", exc=Unescapable)
    assert escape.custom_value("a b", "double") == '"a b"'
    assert escape.custom_value('say "hi"', "double") == '"say \\"hi\\""'
    assert escape.custom_value("a b", "backslash") == "a\\ b"
    assert escape.custom_value("a b", "none") == "a b"
    print("escape: hush and simple parser lines, refusals, line limit, custom quoting  OK")


def test_profile():
    p, warnings = profile.parse_profile({
        "type": "uboot", "vars": {"ipaddr": "{ip}", "bootcmd": "bootm ${loadaddr}",
                                  "serverip": "10.0.0.1"},
        "params": [{"name": "ip", "kind": "ipv4"}, {"name": "spare"}],
        "options": {"method": "B", "reset": {"method": "dtr", "pulse_ms": 100}},
        "credentials": {"stop_string": "s3cret", "webhook_url": ""}})
    assert p["vars"]["bootcmd"] == "bootm ${loadaddr}" and p["options"]["method"] == "B"
    assert p["options"]["reset"]["method"] == "dtr" and p["options"]["reset"]["pulse_ms"] == 100
    assert any("spare" in w for w in warnings), warnings
    assert profile.placeholders("bootm ${loadaddr} {ip}") == {"ip"}
    vals = profile.resolve_values(p, {"ip": "10.0.0.7", "spare": "x"})
    assert profile.resolved_vars(p, vals)["ipaddr"] == "10.0.0.7"
    assert profile.resolved_vars(p, vals)["bootcmd"] == "bootm ${loadaddr}"
    raises(profile.resolve_values, p, {"ip": "nope", "spare": "x"}, contains="IPv4",
           exc=SequenceError)
    raises(profile.resolve_values, p, {"spare": "x"}, contains="needs a value", exc=SequenceError)
    assert profile.resolve_values(p, {}, partial=True) == {}
    # the credentials: never in a view; REDACTED keeps, "" clears
    v = profile.view(p, "base")
    assert v["credentials"]["stop_string"] == profile.REDACTED and v["name"] == "base"
    assert v["credentials"]["webhook_url"] == "" and "s3cret" not in repr(v)
    p2, _w = profile.parse_profile({**v, "vars": {"a": "1"}}, p)
    assert p2["credentials"]["stop_string"] == "s3cret"
    p3, _w = profile.parse_profile({"vars": {}, "credentials": {"stop_string": ""}}, p)
    assert p3["credentials"]["stop_string"] == ""
    # errors name the part
    for raw, part in (({"vars": {"a b": "1"}}, "vars."),
                      ({"vars": {"a": "x\ny"}}, "line break"),
                      ({"type": "x"}, "type"),
                      ({"options": {"ram_addr": "nowhere"}}, "ram_addr"),
                      ({"options": {"bogus": 1}}, "unknown fields"),
                      ({"options": {"autoboot": {"regex": "("}}}, "autoboot.regex"),
                      ({"options": {"reset": {"method": "pdu"}}}, "reset.method"),
                      ({"credentials": {"webhook_url": "ftp://x"}}, "webhook_url"),
                      ({"type": "custom", "custom": {"set": "set {name}"}}, "custom.set"),
                      ({"type": "custom", "custom": {"read_regex": "(.*)"}}, "read_regex"),
                      ({"custom": {"set": "x {name} {value}"}}, "custom"),
                      ({"params": [{"name": "a"}, {"name": "a"}]}, "same name")):
        raises(profile.parse_profile, raw, contains=part, exc=SequenceError)
    # a profile from an environment's text
    p4, w4 = profile.parse_profile({"text": "a=1\r\nb=two words\r\nEnvironment size: 9/99 bytes\r\n"})
    assert p4["vars"] == {"a": "1", "b": "two words"}
    raises(profile.parse_profile, {"text": "a=1\nb=x\ny\n"}, contains="several lines",
           exc=SequenceError)
    c, _w = profile.parse_profile({"type": "custom", "custom": {
        "set": "nv {name}={value}", "delete": "nv -r {name}", "read": "nv",
        "read_regex": r"^\s*(?P<name>\S+): (?P<value>.*)$", "quote": "double"}})
    assert c["custom"]["set"] == "nv {name}={value}" and c["custom"]["quote"] == "double"
    print("profile: validation, parameters (not ${...}), credentials REDACTED, custom, text  OK")


def probe(**kw):
    base = dict(mode="uboot", commands=["env", "printenv", "setenv", "saveenv", "loady",
                                        "loadx", "crc32", "bdinfo", "reset"],
                env_import=True, env_default="-a", setenv_force=True, parser="hush",
                size=(200, 8000), dram=[(0x40000000, 0x20000000)], relocaddr=0x5FF00000,
                sp=0x5EE00000)
    base.update(kw)
    return Probe(**base)


BOARD = {"bootdelay": "2", "loadaddr": "0x40200000", "ethaddr": "00:11:22:33:44:55",
         "serial#": "A1", "stdout": "serial", "old": "x"}


def opts(**kw):
    o = profile.default_options()
    o.update(kw)
    return o


def test_plan():
    # A: env import, loady, a safe RAM address (${loadaddr})
    pl = make_plan({"bootdelay": "5", "new": "v", "old": ""}, "merge", BOARD, probe(), opts())
    assert pl.method == "A" and not pl.problems, pl.to_dict()
    assert pl.sets == {"bootdelay": "5", "new": "v"} and pl.deletes == ["old"]
    assert pl.ram_addr == 0x40200000 and pl.import_data == b"bootdelay=5\nnew=v\nold=\n"
    assert pl.expected["old"] is None and pl.expected["ethaddr"] == "00:11:22:33:44:55"
    # a value already so is not written again
    pl = make_plan({"bootdelay": "2"}, "merge", BOARD, probe(), opts())
    assert not pl.sets and pl.method == "B"
    # no env import / no loady: B; a value B can't write is then refused
    pl = make_plan({"x": "a b"}, "merge", BOARD, probe(env_import=False), opts())
    assert pl.method == "B" and pl.lines == [("x", "setenv x 'a b'")] and not pl.problems
    pl = make_plan({"x": "it's"}, "merge", BOARD, probe(env_import=False), opts())
    assert pl.problems and pl.problems[0][0] == "unescapable", pl.problems
    pl = make_plan({"x": "it's"}, "merge", BOARD, probe(), opts())
    assert pl.method == "A" and not pl.problems
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(commands=["env", "setenv"]), opts())
    assert pl.method == "B"
    # simple parser: blanks in a row refused for B
    pl = make_plan({"x": "a  b"}, "merge", BOARD, probe(parser="simple", env_import=False),
                   opts())
    assert pl.problems and "blanks" in pl.problems[0][1]
    # method fixed by the request
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), method="B")
    assert pl.method == "B" and not pl.problems
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(env_import=False), opts(), method="A")
    assert pl.problems[0][1].startswith("method A: this U-Boot has no `env import`")
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), method="C")
    assert "Linux" in pl.problems[0][1]
    # RAM: outside DRAM, too close to U-Boot, no ${loadaddr}
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), ram_addr="0x10000000")
    assert pl.method == "B" and not pl.problems   # (auto falls back)
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), ram_addr="0x10000000",
                   method="A")
    assert "not inside the board's DRAM" in pl.problems[0][1]
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), ram_addr="0x5ED00000",
                   method="A")
    assert "too close" in pl.problems[0][1], pl.problems
    pl = make_plan({"x": "1"}, "merge", {}, probe(), opts(), method="A")
    assert "no RAM address" in pl.problems[0][1]
    pl = make_plan({"x": "1"}, "merge", {"kernel_addr_r": "0x40400000"}, probe(), opts())
    assert pl.method == "A" and pl.ram_addr == 0x40400000 and "kernel_addr_r" in pl.warnings[0]
    assert plan.resolve_addr("${loadaddr}", BOARD) == 0x40200000
    assert plan.resolve_addr("82000000", {}) == 0x82000000
    # overflow: refused before anything is written
    pl = make_plan({"big": "x" * 9000}, "merge", BOARD, probe(), opts())
    assert pl.problems[0][0] == "overflow", pl.problems
    # identity
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), expect={"serial#": "B2"})
    assert pl.problems[0][0] == "identity"
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(), opts(), expect={"serial#": "A1"})
    assert not pl.problems
    # protected: kept with a warning; a first set; forced
    pl = make_plan({"ethaddr": "66:55:44:33:22:11"}, "merge", BOARD, probe(), opts())
    assert not pl.protected_sets and "protected" in pl.warnings[0]
    assert pl.expected["ethaddr"] == "00:11:22:33:44:55"
    pl = make_plan({"eth1addr": "66:55:44:33:22:11"}, "merge", BOARD, probe(), opts())
    assert pl.protected_sets == {"eth1addr": "66:55:44:33:22:11"}
    pl = make_plan({"ethaddr": "66:55:44:33:22:11"}, "merge", BOARD, probe(), opts(), force=True)
    assert pl.protected_sets == {"ethaddr": "66:55:44:33:22:11"} and not pl.problems
    pl = make_plan({"ethaddr": "66:55:44:33:22:11"}, "merge", BOARD,
                   probe(setenv_force=False), opts(), force=True)
    assert pl.problems and "-f" in pl.problems[0][1]
    lines = plan.protected_lines(pl, probe(), opts(), {"ethaddr": "66:55:44:33:22:11"})
    assert lines == [("ethaddr", "setenv -f ethaddr '66:55:44:33:22:11'")], lines
    # exact: the others deleted, protected and volatile kept
    pl = make_plan({"bootdelay": "2", "loadaddr": "0x40200000"}, "exact", BOARD, probe(),
                   opts())
    assert pl.deletes == ["old"], pl.deletes
    assert plan.verify(pl, {**BOARD, "old": "x"}) == [{"name": "old", "want": None, "have": "x"}]
    assert plan.verify(pl, {k: v for k, v in BOARD.items() if k != "old"}) == []
    assert plan.verify(pl, {**{k: v for k, v in BOARD.items() if k != "old"}, "extra": "1"}) \
        == [{"name": "extra", "want": None, "have": "1"}]
    # factory: env default -a; only -f: forced only
    pl = make_plan({"x": "1"}, "factory", BOARD, probe(), opts())
    assert not pl.problems and pl.sets == {"x": "1"}
    pl = make_plan({}, "factory", BOARD, probe(env_default="-f"), opts())
    assert "env default -f" in pl.problems[0][1]
    pl = make_plan({}, "factory", BOARD, probe(env_default="-f"), opts(), force=True)
    assert not pl.problems
    pl = make_plan({}, "factory", BOARD, probe(env_default=""), opts())
    assert pl.problems
    # Linux: C, with fw tools
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(mode="linux", fw_tools=True), opts())
    assert pl.method == "C" and not pl.problems
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(mode="linux"), opts())
    assert "fw_printenv" in pl.problems[0][1]
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(mode="linux", fw_tools=True), opts(),
                   method="B")
    assert "runs Linux" in pl.problems[0][1]
    pl = make_plan({"x": "1"}, "factory", BOARD, probe(mode="linux", fw_tools=True), opts())
    assert "fw_setenv has no default" in pl.problems[0][1]
    # custom: B with its templates; a delete without a delete template refused
    custom = dict(profile.CUSTOM, set="config set {name} {value}", delete="", quote="double")
    pl = make_plan({"x": "a b", "old": ""}, "merge", BOARD, probe(mode="custom"), opts(),
                   custom=custom)
    assert pl.method == "B" and pl.lines == [("x", 'config set x "a b"')]
    assert "delete template" in pl.problems[0][1]
    # multi-line values refused
    pl = make_plan({"x": "a\nb"}, "merge", BOARD, probe(), opts())
    assert pl.problems[0][0] == "multiline"
    print("plan: methods from the probe, pre-checks, protected, exact, factory, verify  OK")


def test_section():
    notes = []
    s = section.normalize({"profiles": {"ok": {"vars": {}}, "bad name": {}, "x": 3},
                           "mappings": {"m1": {"profile": "ok"}, "m2": "x"}}, notes)
    assert list(s["profiles"]) == ["ok"] and list(s["mappings"]) == ["m1"], s
    assert len(notes) == 3, notes
    assert section.normalize("x", notes) == section.empty()
    section.prune(s, {"m9"})
    assert s["mappings"] == {}
    s["profiles"]["base"] = profile.parse_profile({"vars": {"ip": "{ip}"},
                                                   "params": [{"name": "ip", "kind": "ipv4"},
                                                              {"name": "n", "default": "1"}]})[0]
    d = section.parse_default({"profile": "base", "values": {"ip": "10.0.0.9"},
                               "mode": "exact", "ram_addr": "0x41000000",
                               "expect": {"serial#": "A1"}}, s)
    assert d == {"profile": "base", "values": {"ip": "10.0.0.9"}, "mode": "exact",
                 "ram_addr": "0x41000000", "expect": {"serial#": "A1"}}, d
    raises(section.parse_default, {"profile": "nope"}, s, contains="no profile", exc=SequenceError)
    raises(section.parse_default, {"profile": "base"}, s, contains="needs a value",
           exc=SequenceError)
    raises(section.parse_default, {"profile": "base", "values": {"ip": "10.0.0.9"},
                                   "mode": "factory"}, s, contains="mode", exc=SequenceError)
    raises(section.parse_default, {"profile": "base", "values": {"ip": "10.0.0.9"},
                                   "expect": {"x": "1"}}, s, contains="expect",
           exc=SequenceError)
    assert section.users_of(s, "base") == []
    s["profiles"]["broken"] = {"vars": {"a b": "1"}}
    assert section.problem(s["profiles"]["broken"])
    # config.json: written only when it has something; read back
    cfg = AppConfig.from_dict({})
    assert "bootenv" not in cfg.to_dict()
    cfg.bootenv = s
    again = AppConfig.from_dict(cfg.to_dict())
    assert again.bootenv["profiles"]["base"]["vars"] == {"ip": "{ip}"}
    print("section: normalized, pruned, a default environment checked, config.json  OK")


def main():
    test_envtext()
    test_escape()
    test_profile()
    test_plan()
    test_section()


if __name__ == "__main__":
    main()
