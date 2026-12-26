"""The bootloader environment's pure parts (ser2netweb/bootenv/): no device, no server.

  * envtext: printenv / fw_printenv / `env export -t` parsed (the "Environment size"
    line, values over several lines, CRLF, comments, a name given twice, the export
    escapes), the text `env import -t` reads (backslashes escaped), CRC32 and POSIX
    cksum, differences;
  * names (strict: no ; $ quotes blanks, not starting with - or #) and values (no control
    character) everywhere a name or value reaches a command line;
  * escape: setenv lines for hush (single quotes keep $ ; and blanks; the name quoted too)
    and the simple parser (blanks in a row, a trailing backslash, more than 16 words
    refused), a single quote refused for both, the console's line limit, odd names, -f,
    custom quoting (none passes plain values only);
  * profile: validation with the wrong part named, ${loadaddr} is no parameter, values
    filled in, the credentials (REDACTED keeps, "" clears, views never show them), the
    custom templates, an environment's text read into a profile;
  * plan: the method chosen from what the probe found (A with env import, loady and a
    safe RAM address; B without env import or loady; a value B can't write refused when A
    can't be used; C on Linux; B for a custom profile), the pre-checks (overflow, the
    board's identity, the RAM address outside DRAM or too close to U-Boot), protected and
    write-once variables (kept with a warning, a first set, forced), exact (the others
    deleted, protected and volatile kept), factory (env default -a, -f only forced), the
    read-back's comparison, the whole environment intended after, the protected write-back
    checked before anything is written (a value a setenv line can't carry goes by import
    when A can be used, else refused), baudrate, the board's DRAM unknown, fw_printenv's
    default environment;
  * the bulk CSV: bounded, no sniffing (a crafted header is read at once);
  * the second review's: saveenv's answers per medium and version (U-Boot's sources:
    old NOR, redundant SPI, EEPROM, NAND with a bad block, MMC, UBI, FAT, the 2018.03+
    "OK" / "Failed (n)", QEMU's flash timeout, a lost redundancy), U-Boot's printenv read
    with its export escaping (a backslash, a value of several lines whose later line looks
    like serial#=...), a backslash refused on setenv lines, a custom profile's double
    quoting (\\ " $ ` escaped, ! refused) and no value starting with -, {{name}} as a
    literal, the reset webhook's parameters (URL-encoded, JSON strings, never in the host);
  * section: config.json's bootenv section normalized, pruned, a default environment
    checked;
  * the 3.13 review's: values over very many lines, lost and undecodable characters, the
    board's own baudrate, webhook URLs no request can be sent to.

Run: python3 tests/bootenv/test_bootenv_unit.py
"""
from __future__ import annotations

import os
import sys
import time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.bootenv import board, envtext, escape, plan, profile, resetq, section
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


def test_names_values():
    for name in ("bootdelay", "serial#", "eth1addr", "a.b:c/d+e@f%g,h-i", "_x"):
        assert envtext.safe_name(name), name
    for name in ("-f", "#x", "x;$evil", "x;saveenv", "a b", "a=b", "", "x'y", 'x"y', "x\\y",
                 "x$y", "x\x03", "x\ty", "x" * 129):
        assert not envtext.safe_name(name), name
        raises(profile.parse_vars, {name: "1"}, exc=SequenceError)
        raises(escape.setenv_line, name, "1", "hush", exc=Unescapable)
    for value in ("a\x03b", "a\x1bb", "a\x00", "a\x7f", "a\nb", "a\rb"):
        assert envtext.has_control(value), value
        raises(profile.parse_vars, {"x": value}, exc=SequenceError)
        raises(escape.setenv_line, "x", value, "hush", exc=Unescapable)
        raises(escape.custom_value, value, "single", exc=Unescapable)
    assert not envtext.has_control("a\tb") and envtext.has_control("a\tb", tab=False)
    env = envtext.parse("-f=x\nok=1\nbad=a\x1b[31mb\n")
    assert env.unsafe == {"-f", "bad"} and "ok" not in env.unsafe, env.unsafe
    # a reset command holds no parameter and nothing a command line would read
    for command in ("reset; saveenv", "reset {x}", "reboot $(x)", "a`b`"):
        raises(profile.parse_profile, {"options": {"reset": {"method": "command",
                                                              "command": command}}},
               contains="reset.command", exc=SequenceError)
    print("names and values: strict names, no control characters, plain reset commands  OK")


def test_escape():
    line = escape.setenv_line
    assert line("bootargs", "console=ttyS0 root=/dev/mmcblk0p2 rw", "hush") == \
        "setenv 'bootargs' 'console=ttyS0 root=/dev/mmcblk0p2 rw'"
    assert line("bootcmd", "run a; bootm ${loadaddr}", "hush") == \
        "setenv 'bootcmd' 'run a; bootm ${loadaddr}'"
    assert line("x", "a  b\tc ", "hush") == "setenv 'x' 'a  b\tc '"
    assert line("x", "", "hush") == "setenv 'x'"
    assert line("ethaddr", "00:11:22:33:44:55", "hush", force=True) == \
        "setenv -f 'ethaddr' '00:11:22:33:44:55'"
    assert line("serial#", "A1", "simple") == "setenv 'serial#' 'A1'"
    raises(line, "x", "it's", "hush", contains="single quote", exc=Unescapable)
    raises(line, "x", "it's", "simple", contains="single quote", exc=Unescapable)
    raises(line, "x", "a  b", "simple", contains="blanks", exc=Unescapable)
    raises(line, "x", " a", "simple", contains="blanks", exc=Unescapable)
    raises(line, "x", "a\\", "simple", contains="backslash", exc=Unescapable)
    # (U-Boot's hush reads a backslash inside single quotes: refused, A writes it)
    for parser in ("hush", "simple"):
        for value in ("a\\b", "x\\;reset", "ends with \\"):
            raises(line, "x", value, parser, contains="backslash", exc=Unescapable)
    raises(line, "x", " ".join(["w"] * 15), "simple", contains="words", exc=Unescapable)
    assert line("x", " ".join(["w"] * 14), "simple")
    raises(line, "-f", "ethaddr", "hush", contains="name", exc=Unescapable)
    # an unknown parser gets the simple parser's (stricter) rules
    raises(line, "x", "a  b", "unknown", exc=Unescapable)
    raises(line, "x", "v" * 300, "hush", contains="more than the console takes", exc=Unescapable)
    assert line("x", "v" * 300, "hush", line_max=1024)
    raises(line, "a;b", "1", "hush", contains="name", exc=Unescapable)
    raises(line, "x", "a\nb", "hush", contains="line break", exc=Unescapable)
    assert escape.custom_value("a b", "double") == '"a b"'
    assert escape.custom_value('say "hi"', "double") == '"say \\"hi\\""'
    # double quotes: nothing a shell expands inside them is left live
    assert escape.custom_value("$(reboot) `id` a\\b", "double") == \
        '"\\$(reboot) \\`id\\` a\\\\b"'
    raises(escape.custom_value, "hi!", "double", contains="!", exc=Unescapable)
    for quote in ("single", "double", "backslash", "none"):
        raises(escape.custom_value, "-s /etc/x", quote, contains="option", exc=Unescapable)
    assert escape.custom_value("a b", "backslash") == "a\\ b"
    assert escape.custom_value("a;b$c", "backslash") == "a\\;b\\$c"
    assert escape.custom_value("a b", "none") == "a b"
    raises(escape.custom_value, "a;reboot", "none", contains="unquoted", exc=Unescapable)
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
    for raw, part in (({"vars": {"a b": "1"}}, "vars."), ({"vars": {"-f": "1"}}, "vars."),
                      ({"vars": {"a": "x\x03reboot"}}, "control character"),
                      ({"vars": {"a": "x\ny"}}, "line break"),
                      ({"type": "x"}, "type"),
                      ({"options": {"ram_addr": "nowhere"}}, "ram_addr"),
                      ({"options": {"bogus": 1}}, "unknown fields"),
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
    assert pl.method == "B" and pl.lines == [("x", "setenv 'x' 'a b'")] and not pl.problems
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
    # the board's DRAM unknown (no bdinfo): A only with an admin's literal address
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(dram=[], sp=None, relocaddr=None), opts())
    assert pl.method == "B" and pl.ram_addr is None, pl.to_dict()
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(dram=[], sp=None, relocaddr=None),
                   opts(ram_addr="0x40200000"))
    assert pl.method == "A" and pl.ram_addr == 0x40200000
    # no stack pointer: 64 MiB below relocaddr (and the environment's size) is U-Boot's
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(sp=None), opts(), ram_addr="0x5BF00000",
                   method="A")
    assert "too close" in pl.problems[0][1], pl.problems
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
    assert pl.restore_lines == [("ethaddr", "setenv -f 'ethaddr' '66:55:44:33:22:11'")], \
        pl.restore_lines
    pl = make_plan({"ethaddr": "66:55:44:33:22:11"}, "merge", BOARD,
                   probe(setenv_force=False), opts(), force=True)
    assert pl.problems and "-f" in pl.problems[0][1]
    # exact: the others deleted, protected and volatile kept
    pl = make_plan({"bootdelay": "2", "loadaddr": "0x40200000"}, "exact", BOARD, probe(),
                   opts())
    assert pl.deletes == ["old"], pl.deletes
    assert plan.verify(pl, {**BOARD, "old": "x"}) == [{"name": "old", "want": None, "have": "x"}]
    assert plan.verify(pl, {k: v for k, v in BOARD.items() if k != "old"}) == []
    assert plan.verify(pl, {**{k: v for k, v in BOARD.items() if k != "old"}, "extra": "1"}) \
        == [{"name": "extra", "want": None, "have": "1"}]
    assert pl.intended == {k: v for k, v in BOARD.items() if k != "old"}
    # exact leaves names it can't name (and U-Boot's undeletable ones)
    pl = make_plan({}, "exact", {**BOARD, "-f": "x", "baudrate": "115200"}, probe(), opts())
    assert "-f" not in pl.deletes and "baudrate" not in pl.deletes and "old" in pl.deletes
    assert any("'-f' is left" in w for w in pl.warnings), pl.warnings
    # control characters and odd names in what is wanted: refused
    pl = make_plan({"x": "a\x03reboot"}, "merge", BOARD, probe(), opts())
    assert pl.problems[0][0] == "invalid", pl.problems
    pl = make_plan({"-f": "ethaddr"}, "merge", BOARD, probe(), opts())
    assert pl.problems[0][0] == "invalid", pl.problems
    # baudrate: the console's speed would change under the job
    pl = make_plan({"baudrate": "9600"}, "merge", BOARD, probe(), opts())
    assert pl.problems[0][0] == "baudrate"
    assert not make_plan({"baudrate": "9600"}, "merge", BOARD, probe(), opts(),
                         force=True).problems
    # factory: env default -a; only -f: forced only
    pl = make_plan({"x": "1"}, "factory", BOARD, probe(), opts())
    assert not pl.problems and pl.sets == {"x": "1"} and pl.intended is None
    # factory: every protected value written back, checked first: a line it can't take
    # goes by import (A), else the plan is refused before env default runs
    board = {**BOARD, "keep": "it's", "big": "y" * 400}
    pl = make_plan({}, "factory", board, probe(), opts(protected=["ethaddr", "serial#", "keep",
                                                                   "big"]))
    assert not pl.problems, pl.problems
    assert set(pl.restore) == {"ethaddr", "serial#", "keep", "big"}
    assert set(pl.restore_import) == {"keep", "big"} and \
        {n for n, _l in pl.restore_lines} == {"ethaddr", "serial#"}
    pl = make_plan({}, "factory", board, probe(env_import=False),
                   opts(protected=["ethaddr", "keep"]))
    assert pl.problems and "keep (protected) could not be written back" in pl.problems[0][1]
    pl = make_plan({}, "factory", {**BOARD, "ml": "a\nb"}, probe(), opts(protected=["ml"]),
                   multiline={"ml"})
    assert pl.problems and "ml (protected)" in pl.problems[0][1]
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
    # fw_printenv showed its default environment (bad CRC): C refused unless forced
    pl = make_plan({"x": "1"}, "merge", BOARD, probe(mode="linux", fw_tools=True), opts(),
                   default_shown=True)
    assert pl.problems[0][0] == "default_env"
    assert not make_plan({"x": "1"}, "merge", BOARD, probe(mode="linux", fw_tools=True), opts(),
                         default_shown=True, force=True).problems
    pl = make_plan({"x": "a\tb"}, "merge", BOARD, probe(mode="linux", fw_tools=True), opts())
    assert "tab" in pl.problems[0][1]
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


def test_csv():
    import time
    from ser2netweb.bootenv.service import parse_rows_csv
    targets, key = parse_rows_csv("serial#;ip\nA1;10.0.0.1\nB2;10.0.0.2\n", {"ip"},
                                  lambda ref: None)
    assert key == "serial#" and targets[0].by_serial == {"A1": {"ip": "10.0.0.1"},
                                                         "B2": {"ip": "10.0.0.2"}}
    targets, key = parse_rows_csv("mapping\tip\nm1\t10.0.0.1\n", {"ip"}, lambda r: r)
    assert key == "mapping" and targets[0].mapping == "m1"
    t0 = time.perf_counter()   # (csv.Sniffer took minutes on this; now refused at once)
    raises(parse_rows_csv, ',"' * 20000, set(), lambda r: r, exc=SequenceError)
    raises(parse_rows_csv, "mapping\n" + "x\n" * 10001, set(), lambda r: r,
           contains="rows", exc=SequenceError)
    raises(parse_rows_csv, "mapping,ip\nm1," + "1" * 2000 + "\n", {"ip"}, lambda r: r,
           contains="field", exc=SequenceError)
    assert time.perf_counter() - t0 < 2.0
    print("bulk CSV: separator from the header, bounded rows / lines / fields, fast  OK")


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


def test_rereview():
    from ser2netweb.bootenv.device import saveenv_answer
    answers = {
        # 2018.03 and later (env/env.c): the verdict ends the output
        "Saving Environment to Flash... Erasing Flash...\n. done\nErased 1 sectors\n"
        "Writing to Flash... 9....8....7....6....5....4....3....2....1....done\n"
        "Protected 1 sectors\nOK": "ok",
        "Saving Environment to MMC... Writing to MMC(0)... OK": "ok",
        "Saving Environment to SPIFlash... Erasing SPI flash...Writing to SPI flash...done"
        "\nValid environment: 2\nOK": "ok",
        "Saving Environment to Flash... Erasing Flash...\n. done\nErased 1 sectors\n"
        "Writing to Flash... Flash buffer write timeout at address 4000000 data ffff\n"
        "Failed (1)": "failed",
        "Saving Environment to MMC... Writing to MMC(0)... failed\nFailed (1)": "failed",
        "Saving Environment to FAT... Unable to use mmc 0:1...\nFailed (1)": "failed",
        "Saving Environment to nowhere... not possible": "nowhere",
        "Saving Environment to Flash... not initialized": "nowhere",
        # before 2018.03: the medium's lines only
        "Saving Environment to Flash...\nUn-Protected 1 sectors\nErasing Flash...\n. done\n"
        "Erased 1 sectors\nWriting to Flash... done\nProtected 1 sectors": "ok",
        "Saving Environment to SPI Flash...\nSF: Detected n25q128a13 with page size 256 "
        "Bytes, erase size 64 KiB, total 16 MiB\nErasing SPI flash...Writing to SPI flash..."
        "done\nValid environment: 2": "ok",
        # (a quiet medium: its failure prints nothing either — unknown without the nonce)
        "Saving Environment to EEPROM...": "unknown",
        "Saving Environment to NAND...\nErasing NAND...\n\rSkipping bad block at  0x00400000"
        "\n\rErasing at 0x4e0000 -- 100% complete.\nWriting to NAND... OK": "ok",
        "Saving Environment to NAND...\nErasing NAND...\nWriting to NAND... FAILED!": "failed",
        "Saving Environment to NAND...\nErasing NAND...\nWriting to NAND... FAILED!\n"
        "Erasing redundant NAND...\nWriting to redundant NAND... OK\n"
        "Warning: primary env write failed, redundancy is lost!": "ok",
        "Saving Environment to MMC...\nWriting to MMC(0)... done": "ok",
        "Saving Environment to UBI...\nWriting to UBI... \n** Unable to write env to "
        "ubi0:env **": "failed",
        "Saving Environment to Flash...\nErasing Flash...\nTimeout writing to Flash": "failed",
        "Saving Environment to Something...\nsomething else": "unknown",
        # (the third review's: failures that printed no known marker before)
        "Saving Environment to MMC...\n!No MMC card found": "failed",
        "Saving Environment to FAT...\n** Bad device mmc 0 **": "failed",
        "Saving Environment to FAT...\n** No partition table - mmc 0 **": "failed",
        "Saving Environment to FAT...\n** Invalid partition 1 **": "failed",
        "": "unknown",   # (2018.03-2019.x: no save in the medium prints nothing)
        "Saving Environment to SPI Flash...\nSF: Unsupported flash IDs: manuf 00\n*** "
        "Warning - spi_flash_probe() failed, using default environment": "defaults",
    }
    for text, want in answers.items():
        got, note = saveenv_answer(text.replace("\n", "\r\n"))
        assert got == want, (text, got, want)
        if "redundancy is lost" in text:
            assert "redundancy is lost" in note
    # "Unknown command": no saveenv at all, or (the board's help listed it) a mangled line
    assert saveenv_answer("Unknown command 'saveenv' - try 'help'", has_saveenv=False)[0] \
        == "nowhere"
    assert saveenv_answer("Unknown command 'xsaveenv' - try 'help'")[0] == "failed"
    # a custom profile's unquoted words never pass an option to fw_setenv
    for value in ("a -s /etc/fw.script", " -c /tmp/x", "x --help"):
        raises(escape.custom_value, value, "none", exc=Unescapable)
    assert escape.custom_value("a-b c-d", "none") == "a-b c-d"
    # a pasted U-Boot printenv (it ends with its size line) is read export-escaped
    assert envtext.guess_format("a=x\\\\y\n\nEnvironment size: 10/100 bytes\n") == "export"
    assert envtext.guess_format("a=x\\y\n") == "printenv"
    p, _w = profile.parse_profile({"text": "a=x\\\\y\nEnvironment size: 10/100 bytes"})
    assert p["vars"]["a"] == "x\\y", p["vars"]
    # a mark's board: the same by serial# / ethaddr, unknown without either
    from ser2netweb.bootenv.service import same_board
    assert same_board({"serial#": "A"}, {"serial#": "A", "ethaddr": "x"}) is True
    assert same_board({"serial#": "A"}, {"serial#": "B"}) is False
    assert same_board({"board": "x"}, {"serial#": "B"}) is None
    assert same_board(None, {"serial#": "B"}) is None
    # a mark file that can't be read is a mark
    import tempfile
    from ser2netweb.bootenv.snapshots import Snapshots
    with tempfile.TemporaryDirectory() as tmp:
        snaps = Snapshots(tmp)
        snaps.mark("m1", {"state": "left", "identity": {"serial#": "A"}})
        snaps.mark("m1", {"state": "left", "identity": {"serial#": "B"}}, "0123456789ab")
        import os
        os.makedirs(os.path.join(tmp, "m2"))
        with open(os.path.join(tmp, "m2", "dirty.json"), "w") as fh:
            fh.write("{broken")
        marks = snaps.marks()
        assert set(marks) == {"m1", "m1@0123456789ab", "m2"}, marks
        assert marks["m2"]["state"] == "unreadable" and marks["m1@0123456789ab"]["mapping"] \
            == "m1"
        snaps.unmark("m1", "0123456789ab")
        assert set(snaps.marks()) == {"m1", "m2"}
    # U-Boot's printenv: escaped as env export -t, the size last
    out = ("bootcmd=run a\\; boot\nbs=a\\\\b\\\\\\\\c\nml=first\\\nserial#=FAKE\n"
           "serial#=A1\n\nEnvironment size: 99/8188 bytes\n")
    env = envtext.parse(out, "export")
    assert env.vars["bs"] == "a\\b\\\\c" and env.vars["serial#"] == "A1", env.vars
    assert env.vars["ml"] == "first\nserial#=FAKE" and "ml" in env.unwritable, env.vars
    assert env.vars["bootcmd"] == "run a; boot" and env.size == (99, 8188)
    # {{name}}: the text {name}, no parameter
    assert profile.placeholders("{{x}} {y} ${z}") == {"y"}
    assert profile.substitute("{{x}} {y}", {"x": "1", "y": "2"}) == "{x} 2"
    assert profile.literal("{x} }{ ${y} {{z}}") == "{{x}} }{ ${y} {{{z}}}"
    # (three braces are what literal() writes for the text {{z}}: no value in braces here)
    assert profile.substitute(profile.literal("{x} }{ ${y} {{z}}"), {"x": "1", "z": "2"}) == \
        "{x} }{ ${y} {{z}}"
    assert profile.substitute(profile.literal("{x} }{ ${y}"), {"x": "1"}) == "{x} }{ ${y}"
    # the reset webhook
    url = profile.webhook_url("http://pdu.lan/outlet/{outlet}?a={act}",
                              {"outlet": "3/../all", "act": "cycle&all=1"})
    assert url == "http://pdu.lan/outlet/3%2F..%2Fall?a=cycle%26all%3D1", url
    raises(profile.webhook_url, "http://{pdu}/x", {"pdu": "evil.example"}, exc=ValueError)
    raises(profile.webhook_url, "http://pdu/{outlet}", {}, contains="no value",
           exc=LookupError)
    body = profile.webhook_body('{"outlet": "{outlet}", "action": "cycle"}',
                                {"outlet": '3", "outlet": "all'})
    import json
    assert json.loads(body) == {"outlet": '3", "outlet": "all', "action": "cycle"}, body
    assert profile.webhook_body("outlet={outlet}&a=1", {"outlet": "3&all=1"}) == \
        "outlet=3%26all%3D1&a=1"
    raises(profile.parse_credentials, {"webhook_url": "http://{pdu}/x"}, None,
           contains="host", exc=SequenceError)
    raises(profile.parse_options, {"reset": {"webhook_body": '{"outlet": {outlet}}'}},
           contains="JSON", exc=SequenceError)
    assert profile.parse_credentials({"webhook_url": "http://pdu/o/{outlet}"}, None)
    print("second review: saveenv answers per medium and version, printenv escapes, "
          "backslashes, custom quoting, {{name}}, webhook parameters; third review: quiet "
          "failures, default environment, mangled lines, unquoted options, pasted "
          "printenv, a mark's board and slots, an unreadable mark  OK")


def test_preview_defaults():
    """3.6.0 ships the feature as a preview: no board reset unless an admin sets one (new
    and existing profiles, the mappings' default environments), /info names it a preview;
    a mark's clearing needs the same board; saveenv's quiet answers prove nothing."""
    import asyncio
    from ser2netweb.bootenv.device import Console, StepFailed, saveenv_answer
    from ser2netweb.bootenv.service import same_board
    from ser2netweb.web.api import API_FEATURES, API_PREVIEW
    assert profile.default_options()["reset"]["method"] == "none"
    for raw in ({"vars": {}}, {"vars": {}, "options": {}},
                {"vars": {}, "options": {"reset": {}}}):
        item, _w = profile.parse_profile(raw)
        assert item["options"]["reset"]["method"] == "none", raw
    item, _w = profile.parse_profile({"vars": {}, "options": {"reset": {"method": "dtr"}}})
    assert item["options"]["reset"]["method"] == "dtr"   # (an admin's explicit setting)
    con = Console.__new__(Console)
    con.o = profile.default_options()
    assert not con.can_reset()
    try:
        asyncio.run(con.reset_board())
    except StepFailed as e:
        assert e.reason == "reset" and "an admin sets one" in e.detail, e.detail
    else:
        raise AssertionError("reset_board ran without a reset in the profile")
    # (3.8.0: the reset is the mapping's board's — none by default there too)
    for kind in board.TYPES:
        assert board.default_board(kind)["options"]["reset"]["method"] == "none"
    assert board.parse_board({"type": "uboot"})["options"]["reset"]["method"] == "none"
    assert set(API_PREVIEW) == {"bootloader-env", "bootloader-board"} \
        and set(API_PREVIEW) <= set(API_FEATURES)
    # (a mark is the same board's only by serial# / ethaddr; nothing to compare: unknown)
    assert same_board({"serial#": "A"}, {"serial#": "A", "ethaddr": "x"}) is True
    assert same_board({"serial#": "A"}, {"serial#": "B"}) is False
    assert same_board({"serial#": "A"}, None) is None and same_board({}, {}) is None
    for text in ("Saving Environment to EEPROM...", "Saving Environment to NVRAM...",
                 "Saving Environment to dataflash..."):
        assert saveenv_answer(text)[0] == "unknown", text
    print("preview: no reset by default (none unless an admin sets one), /info's preview, "
          "same-board marks, quiet saveenv answers unknown  OK")


def test_review_313():
    # ---- envtext: a value over very many lines (its text joined once), bounded notes
    t0 = time.process_time()
    env = envtext.parse("a=1\n" + "x\n" * 400000 + "\nb=2\n")
    took = time.process_time() - t0
    assert took < 10 and len(env.vars["a"]) == 1 + 2 * 400000, (took, len(env.vars["a"]))
    assert env.vars["b"] == "2" and env.multiline == {"a"} and not env.notes, env.notes
    env = envtext.parse("junk\n" * 1000)
    assert len(env.notes) == envtext.NOTES_MAX + 1 and "950 more" in env.notes[-1], env.notes
    env = envtext.parse("a=1\ncont\na=2\nmore\n# c\nb=3\n")
    assert env.vars == {"a": "2\nmore", "b": "3"}, env.vars
    # ---- ... bytes the console's encoding can't decode are never written back
    env = envtext.parse("owner=caf\ufffd\nx=1\n")
    assert env.unsafe == {"owner"} and "can't decode" in env.notes[0], env
    # ---- ... the list's length against U-Boot's "Environment size" line (its escapes and a
    # NUL counted; an old one without the NUL)
    text = "a=1\r\nb=x\\\\y\r\n\r\nEnvironment size: 12/100 bytes\r\n"
    assert envtext.size_fits(text, 12) and not envtext.size_fits(text, 11)
    assert envtext.size_fits(text, 11, exact=False) and not envtext.size_fits(text, 13)
    assert not envtext.size_fits(text.replace("x", ""), 12)
    # ---- ... a deletion of what is not there is no difference
    assert envtext.diff({"a": "1"}, {"a": "1", "gone": ""}) == []
    assert [d["name"] for d in envtext.diff({"a": "1", "gone": "2"}, {"a": "1", "gone": ""})] \
        == ["gone"]
    assert envtext.fw_script({"a": "1 2"}, ["b"], equals=True) == "a=1 2\nb=\n"
    # ---- escape: a shell's brackets too
    assert escape.custom_value("eth[12]^", "backslash") == "eth\\[12\\]\\^"
    # ---- plan: the board's own baudrate is no change of it; what can't be written as meant
    board_ = {**BOARD, "baudrate": "115200"}
    for mode in ("merge", "exact", "factory"):
        pl = make_plan({"baudrate": "115200"}, mode, board_, probe(), opts())
        assert not pl.problems, (mode, pl.problems)
        pl = make_plan({"baudrate": "9600"}, mode, board_, probe(), opts())
        assert [c for c, _t in pl.problems] == ["baudrate"], (mode, pl.problems)
    pl = make_plan({"x": "\u0130"}, "merge", BOARD, probe(), opts(), encoding="cp1252")
    assert "x: the value has characters" in pl.problems[0][1] and "cp1252" in \
        pl.problems[0][1], pl.problems
    pl = make_plan({"x": "a\ufffd"}, "merge", BOARD, probe(), opts())
    assert "could not be decoded" in pl.problems[0][1], pl.problems
    pl = make_plan({"x": "a\ufffd"}, "merge", {**BOARD, "x": "a\ufffd"}, probe(), opts())
    assert not pl.problems, pl.problems   # (left as it is)
    # ---- profile: credentials that are no object (a hand edit) are none
    bad = {"type": "uboot", "vars": {"a": "1"}, "credentials": "x"}
    assert profile.view(bad, "p")["credentials"] == {} and profile.credentials_of(bad) == {}
    item, _w = profile.parse_profile({"vars": {"a": "2"}}, bad)
    assert item["vars"] == {"a": "2"} and not any(item["credentials"].values())
    # ---- webhook URLs: one that can't be split names its field, never itself; one no
    # request can be sent to is refused when it is new and loads when it is stored
    for url, why in (("http://[::1/off", "is not a URL a request can be sent to"),
                     ("http://admin:S3CRET@pdu/off", "can't hold a user name and password"),
                     ("http://pdu:S3CRET/off", "is not a URL a request can be sent to")):
        e = raises(profile.parse_credentials, {"webhook_url": url}, None, exc=SequenceError)
        assert e.path == "credentials.webhook_url" and why in str(e), e
        assert "S3CRET" not in str(e), e
        if "::1" not in url:
            stored = profile.parse_credentials({"webhook_url": url}, {"webhook_url": url})
            kept = profile.parse_credentials({}, stored)
            assert kept["webhook_url"] == url
        e = raises(profile.webhook_url, url, {}, exc=ValueError)
        assert "S3CRET" not in str(e), e
    raises(profile.parse_credentials, {"webhook_header": "X-Key: \u0130"}, None,
           exc=SequenceError)
    assert profile.webhook_url("http://pdu/Power On?a={n}&b=\u00e9#x ", {"n": "1 2"}) \
        == "http://pdu/Power%20On?a=1%202&b=%C3%A9#x"
    # ... a stored board with such a URL is kept: used where it can be, its problem said
    # where not (config.json's load never fails on it)
    def board_with(url):
        raw = board.default_board("uboot")
        raw["options"]["reset"]["method"] = "webhook"
        raw["credentials"]["webhook_url"] = url
        return raw
    notes: list = []
    s = section.normalize({"boards": {"m1": board_with("http://u:S3CRET@pdu/x"),
                                      "m2": board_with("http://[::1/off")}}, notes)
    assert set(s["boards"]) == {"m1", "m2"} and board.problem(s["boards"]["m1"]) == ""
    assert len(notes) == 1 and "m2" in notes[0] and "S3CRET" not in notes[0], notes
    shown = board.readable({**board_with("http://u:S3CRET@pdu/x"), "unknown": 1})
    assert shown["options"]["reset"]["method"] == "webhook", shown["options"]["reset"]
    assert resetq.target_of("http://[::1/off") == "unknown"
    print("review: long values, lost and undecodable characters, brackets, the board's own "
          "baudrate, webhook URLs that can't be sent  OK")


def main():
    test_envtext()
    test_names_values()
    test_escape()
    test_profile()
    test_plan()
    test_csv()
    test_section()
    test_rereview()
    test_preview_defaults()
    test_review_313()
    print("\nPASS: the bootloader environment's pure parts")


if __name__ == "__main__":
    main()
