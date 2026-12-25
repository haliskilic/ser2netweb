"""Importing a classic ser2net file: the less common settings, each with what it becomes
and the warning that says so, and seeded random damage to real files.

Checks (ser2netweb/ser2net_import.py):
  * accepters: a service name as the port (as getservbyname reads it), a NUL in it (no
    service name: skipped, not a crash), a family without a port, extra listen addresses,
    ssl over UDP (held disabled);
  * connectors: no device, a layer that is not imported, a true/false option with
    another value, rdonly; gensio strings split at the commas outside quotes, (...) and
    escapes;
  * options: a timeout past the maximum or not a number, the most and repeated UDP
    targets, an RFC 2217 signature too long or with control characters, several trace
    files, enable that is not on/off, options that are no mapping;
  * a value longer than 64 KB, '*' that is no reference, unknown references and *{file}
    in a define;
  * connections without a name, a body, an accepter; admin, include and unknown entries;
    version 1 and 2 entries in one file; a mapping that does not validate is skipped
    with the reason;
  * defaults: an empty name, a class value that wins over the base value until it is
    deleted again, delete_defaults with a list of classes, a telnet default that is not
    true/false;
  * ser2net.conf: DEFAULT lines (parity, max-connections, flags, telnet_brk_on_sync,
    remctl), RS485CONF, -LOCAL, a missing TRACEFILE, buffer sizes, unknown key=value,
    a port without a device, remctl on a raw port, a continued last line;
  * rotators: pool names made unique, the accepter's notes; more than 1000 rotators or
    ports refused;
  * the reader's nesting backstop: a RecursionError while reading is a ConfigError too;
  * seeded fuzz: real ser2net files with random damage are imported or refused with a
    ConfigError, never another exception; what is imported validates, and comes back
    the same through a ser2netweb export of it (importer.parse_mappings_file).
Pure parsing: no network, no serial hardware.

Run: python3 tests/config/test_ser2net_import_cases.py
"""
import json
import os
import random
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.config import MAX_TIMER_S, UDP_TARGETS_MAX, AppConfig, ConfigError, MappingConfig
from ser2netweb.importer import parse_mappings_file
from ser2netweb.ser2net_import import _split_gensio, parse_ser2net, parse_ser2net_config

FILE_NOTES = ("UUCP lock files", "TCP wrappers", "IPv4 and IPv6", "below 1024")


def parse(text, filename="ser2net.yaml"):
    """parse_ser2net with what every caller relies on: each mapping validates, together
    too. Returns ({name: mapping}, warnings without the file-wide notes, pools)."""
    maps, warns, pools = parse_ser2net(text, filename)[:3]
    assert all(isinstance(w, str) and w for w in warns), warns
    for d in maps:
        MappingConfig.from_dict(d).validate()
    AppConfig(mappings=[MappingConfig.from_dict(d) for d in maps]).validate()
    return ({d["name"]: d for d in maps},
            [w for w in warns if not any(n in w for n in FILE_NOTES)], pools)


def has(warns, *parts):
    return any(all(p in w for p in parts) for w in warns)


def refused(text, want, filename="ser2net.yaml"):
    t = time.monotonic()
    try:
        parse_ser2net_config(text, filename)
    except ConfigError as e:
        assert want in str(e), (want, str(e)[:300])
    else:
        raise AssertionError(f"accepted ({want})")
    assert time.monotonic() - t < 10, f"took {time.monotonic() - t:.1f} s ({want})"


def conn(accepter="tcp,4001", connector="serialdev,/dev/ttyS0", extra="", name="c"):
    return f"connection: &{name}\n  accepter: {accepter}\n  connector: {connector}\n{extra}"


def test_accepters():
    try:
        telnet = socket.getservbyname("telnet")
    except OSError:  # (no services database here)
        telnet = None
    maps, warns, _p = parse(conn("tcp,127.0.0.1,telnet"))
    if telnet is None:
        assert not maps and has(warns, "listen port 'telnet' is not a port number")
    else:
        assert maps["c"]["network"]["port"] == telnet
    for port in ("nosuch-service-xyz", "ü", "0", "65536"):
        maps, warns, _p = parse(conn(f"tcp,{port}"))
        assert not maps and has(warns, "c: skipped: listen port", f"'{port}'"), (port, warns)
    # a NUL in the port (a YAML escape, or the byte itself in ser2net.conf): no service
    # name, skipped with the reason (getservbyname raised ValueError: the import answered
    # 500 instead of saying why)
    maps, warns, _p = parse(conn('"tcp,a\\0b"'))
    assert not maps and has(warns, "c: skipped: listen port"), warns
    maps, warns = parse_ser2net_config("2000\x00:raw:0:/dev/ttyS0:\n", "ser2net.conf")
    assert not maps and any("is not a port number" in w for w in warns), warns
    for text, name in ((conn('"tcp,a\\0b"'), "ser2net.yaml"),
                       ("2000\x00:raw:0:/dev/ttyS0:\n", "ser2net.conf")):
        try:
            parse_mappings_file(text.encode("utf-8"), name)
        except ConfigError as e:  # (nothing to import: said so)
            assert str(e), name
    maps, warns, _p = parse(conn("tcp,ipv4"))
    assert not maps and has(warns, "c: skipped: the accepter has no port")
    maps, warns, _p = parse(conn("tcp,127.0.0.1,4001,::1,4002"))
    assert maps["c"]["network"]["bind_ip"] == "127.0.0.1" and maps["c"]["network"]["port"] == 4001
    assert has(warns, "only the first listen address is imported: 127.0.0.1,4001")
    maps, warns, _p = parse(conn("ssl,udp,4001"))
    assert maps["c"]["enabled"] is False and maps["c"]["network"]["mode"] == "udp"
    assert "tls" not in maps["c"]["network"]
    assert has(warns, "ssl (encryption) is not available here", "imported disabled")
    print("accepters: service names, a family without a port, extra listen addresses, ssl "
          "over UDP held disabled  OK")


def test_connectors():
    maps, warns, _p = parse(conn(connector="serialdev"))
    assert not maps and has(warns, "c: skipped: the connector names no device")
    maps, warns, _p = parse(conn(connector="relpkt,serialdev,/dev/ttyS0,19200n81"))
    assert maps["c"]["serial"]["baudrate"] == 19200
    assert has(warns, "connector layer 'relpkt' is not imported")
    maps, warns, _p = parse(conn(connector="serialdev,/dev/ttyS0,rtscts=maybe,rdonly"))
    assert maps["c"]["network"]["read_only"] is True
    assert maps["c"]["serial"]["flowcontrol"] == "none"
    assert has(warns, "serial option 'rtscts=maybe' has no true/false value, ignored")
    maps, _w, _p = parse(conn(connector="serialdev,/dev/ttyS0,-rdonly"))
    assert "read_only" not in maps["c"]["network"]
    assert _split_gensio('a, "b,c" ,d\\,e,f(g,(h,i)),\'x,y\',,') == \
        ["a", '"b,c"', "d\\,e", "f(g,(h,i))", "'x,y'"]
    assert _split_gensio("a)b,c") == ["a)b", "c"]  # (a stray ')' never goes below 0)
    print("connectors: no device, a layer not imported, a flag that is not true/false, rdonly; "
          "gensio strings split outside quotes, brackets and escapes  OK")


def test_options():
    opts = "  options:\n"
    maps, warns, _p = parse(conn(extra=opts + "    timeout: 99999999999\n"))
    assert maps["c"]["options"]["idle_timeout_s"] == MAX_TIMER_S
    assert has(warns, "timeout 99999999999 s is longer than the maximum", str(MAX_TIMER_S))
    maps, warns, _p = parse(conn(extra=opts + "    timeout: soon\n"))
    assert "idle_timeout_s" not in maps["c"]["options"]
    assert has(warns, "timeout 'soon' is not a number of seconds, ignored")
    # a UDP connection's fixed remote addresses: each once, at most UDP_TARGETS_MAX
    targets = ["10.0.0.2,7000", "10.0.0.2,7000"] + [f"10.0.1.{i},7000" for i in range(40)]
    maps, warns, _p = parse(conn("udp,10.0.0.1,4001", extra=opts + "    connback: "
                                 + " ".join(targets) + "\n"))
    got = maps["c"]["network"]["udp_targets"]
    assert len(got) == UDP_TARGETS_MAX and got[0] == "10.0.0.2:7000" and \
        got.count("10.0.0.2:7000") == 1, got
    assert has(warns, "connback 10.0.1.31,7000: not imported as a UDP target: a mapping has "
               f"at most {UDP_TARGETS_MAX}")
    # the RFC 2217 signature: text of at most 128 characters without control characters
    for sig in ('"' + "x" * 129 + '"', '"a\\tb"'):
        maps, warns, _p = parse(conn("telnet(rfc2217),tcp,4001",
                                     extra=opts + f"    signature: {sig}\n"))
        assert "rfc2217_signature" not in maps["c"]["options"]
        assert has(warns, "the RFC 2217 signature is not imported", "at most 128")
    maps, _w, _p = parse(conn("telnet(rfc2217),tcp,4001",
                              extra=opts + "    signature: " + "x" * 128 + "\n"))
    assert maps["c"]["options"]["rfc2217_signature"] == "x" * 128
    # several trace files: the one for both directions, the others named
    maps, warns, _p = parse(conn(extra=opts + "    trace-both: /var/log/b\n    trace-write: "
                                 "/var/log/w\n    trace-read: /var/log/r\n"))
    assert maps["c"]["options"]["trace_both"] == "/var/log/b"
    for other in ("trace-write", "trace-read"):
        assert has(warns, f"{other} is not imported: one trace file per mapping")
    # enable that is no on/off; options that are no mapping
    maps, warns, _p = parse(conn(extra="  enable: maybe\n"))
    assert maps["c"]["enabled"] is False
    assert has(warns, "enable 'maybe' is not on/off: imported disabled")
    for value in (" hello", " [a, b]"):
        maps, warns, _p = parse(conn(extra="  options:" + value + "\n"))
        assert maps["c"]["options"] == {} and has(warns, "options is not a mapping, ignored")
    maps, warns, _p = parse(conn(extra="  options:\n"))
    assert maps["c"]["options"] == {} and not has(warns, "options")
    print("options: timeouts, UDP targets (each once, at most 32), RFC 2217 signatures, "
          "several trace files, enable, options that are no mapping  OK")


def test_values_and_references():
    refused(conn(extra="  options:\n    banner: '" + "x" * 70000 + "'\n"),
            "banner: the value is longer than 64 KB")
    maps, warns, _p = parse(conn(extra="  options:\n    banner: 'price * 2 *'\n"))
    assert maps["c"]["options"]["banner"] == "price * 2 *"
    maps, warns, _p = parse("define: &d 'a *(nope) b *{/etc/motd}'\n"
                            + conn(extra="  options:\n    banner: '*(d)'\n"))
    assert maps["c"]["options"]["banner"] == "a *(nope) b ", maps["c"]["options"]
    assert "define d: unknown reference *(nope) left as it is" in warns, warns
    assert "define d: *{/etc/motd} (a file on the ser2net host) is left out" in warns, warns
    print("values: over 64 KB refused; '*' that is no reference kept; unknown references and "
          "*{file} in a define reported  OK")


def test_connections_and_entries():
    maps, warns, _p = parse("connection:\n  accepter: tcp,4001\n  connector: serialdev,/dev/ttyS0\n")
    assert list(maps) == ["ser2net-4001"]
    maps, warns, _p = parse("connection: &a\n" + conn("tcp,4002", "serialdev,/dev/ttyS1", name="b")
                            + "connection: &x\n  accepter: tcp,4003\n")
    assert list(maps) == ["b"]
    assert "a: skipped: not a mapping" in warns and \
        "x: skipped: it needs both an accepter and a connector" in warns, warns
    maps, warns, _p = parse("admin:\n  accepter: tcp,3000\ninclude: /etc/ser2net/more.yaml\n"
                            "foo: bar\n" + conn())
    assert list(maps) == ["c"]
    assert has(warns, "the ser2net admin interface is not imported")
    assert has(warns, "include /etc/ser2net/more.yaml: included files are not read")
    assert "unknown top-level entry 'foo' ignored" in warns
    # version 1 and 2 entries in one file: both kinds of references work
    maps, warns, _p = parse("connections:\n  a:\n    accepter: tcp,4001\n    connector: "
                            "serialdev,/dev/ttyS0\n    options:\n      banner: '=(a) *(a)'\n"
                            "define: &d x\n")
    assert maps["a"]["options"]["banner"] == "a a"
    assert "the file mixes ser2net version 1 and version 2 YAML entries" in warns
    # a connection that converts but doesn't validate here: skipped with the reason
    maps, warns, _p = parse(conn(connector="serialdev,/dev/ttyS0,0n81") + conn(
        "tcp,4002", "serialdev,/dev/ttyS1", name="ok"))
    assert list(maps) == ["ok"] and has(warns, "c: skipped: Baud rate must be a positive")
    print("connections: no name, no body, no accepter; admin / include / unknown entries; "
          "version 1 + 2 in one file; one that doesn't validate skipped  OK")


def test_defaults():
    text = """defaults:
  speed:
    value: 19200
  speed:
    value: 38400
    class: serialdev
  rfc2217:
    value: maybe
    class: telnet
  "":
    value: ignored
  notamap: 1
connections:
  before:
    accepter: telnet,tcp,4001
    connector: serialdev,/dev/ttyS0
delete_defaults:
  speed: [serialdev, ser2net]
  "": [serialdev]
  banner: serialdev
connections:
  after:
    accepter: tcp,4002
    connector: serialdev,/dev/ttyS1
"""
    maps, warns, _p = parse(text)
    assert maps["before"]["serial"]["baudrate"] == 38400   # the class's value wins
    assert maps["before"]["network"]["protocol"] == "telnet"   # rfc2217 not taken
    assert maps["after"]["serial"]["baudrate"] == 19200    # the base value again
    assert "default rfc2217: 'maybe' is not true/false, ignored" in warns, warns
    assert has(warns, "delete_default speed: no default of class ser2net is set")
    assert has(warns, "delete_default banner: no default of class serialdev is set")
    assert not has(warns, "ignored") or not has(warns, "default : ")
    maps, warns, _p = parse("default:\n  name: ''\n  value: x\ndelete_default:\n  name: ''\n"
                            "  class: serialdev\n" + conn())
    assert list(maps) == ["c"] and not has(warns, "default"), warns
    print("defaults: a class's value over the base one until deleted, delete_defaults with "
          "a list of classes, an empty name, a telnet default that is not true/false  OK")


def test_v3_conf():
    lines = ["DEFAULT:foo:1", "DEFAULT:parity:even", "DEFAULT:max-connections:2",
             "DEFAULT:xonxoff:true", "DEFAULT:hangup_when_done:true",
             "DEFAULT:telnet_brk_on_sync:true", "DEFAULT:speed:fast",
             "RS485CONF:r1:10:20:1:0", "TRACEFILE:t1:/tmp/t",
             "3000:raw:0::",
             "3001:telnet:0:/dev/ttyS1:-LOCAL r1 tb=missing",
             "3002:raw:0:/dev/ttyS2:chardelay dev-to-tcp-bufsize=128 net-to-dev-bufsize=64 "
             "foo=bar",
             "DEFAULT:remctl:true",
             "3003:raw:0:/dev/ttyS3:",
             "3004:telnet:0:/dev/ttyS4:9600 \\"]
    maps, warns, _p = parse("\n".join(lines) + "\n", "ser2net.conf")
    assert list(maps) == ["ser2net-3001", "ser2net-3002", "ser2net-3003", "ser2net-3004"], maps
    assert "line 1: DEFAULT foo is not imported" in warns, warns
    assert has(warns, "ser2net-3000 (line 10): skipped: no device")
    m1 = maps["ser2net-3001"]
    assert (m1["serial"]["parity"], m1["serial"]["flowcontrol"], m1["serial"]["baudrate"]) == \
        ("E", "xonxoff", 9600), m1["serial"]
    assert m1["serial"]["advanced"]["hangup_when_done"] is True
    assert m1["network"]["max_connections"] == 2 and m1["network"]["protocol"] == "telnet"
    for part in ("-LOCAL (watching the modem control lines) is not imported",
                 "RS485CONF r1 is not imported", "tb=missing: there is no TRACEFILE named missing",
                 "not imported (no equivalent here): telnet-brk-on-sync"):
        assert has(warns, "ser2net-3001 (line 11)", part), part
    m2 = maps["ser2net-3002"]
    assert m2["options"]["pack_max_bytes"] == 128 and m2["options"]["pack_gap_ms"] >= 1
    assert has(warns, "ser2net-3002", "unknown option 'foo=bar' ignored")
    assert has(warns, "ser2net-3002", "not imported (no equivalent here): net-to-dev-bufsize")
    # DEFAULT remctl from line 13 on: RFC 2217 on a telnet port, ignored on a raw one
    assert maps["ser2net-3003"]["network"]["protocol"] == "raw"
    assert has(warns, "ser2net-3003", "remctl (RFC2217) needs a telnet port: ignored")
    assert maps["ser2net-3004"]["network"]["protocol"] == "rfc2217"  # (its line continued)
    assert maps["ser2net-3004"]["network"]["max_connections"] == 1
    # a continuation on the file's very last line (no line break after it)
    maps, warns, _p = parse("3005:raw:0:/dev/ttyS5:19200 \\", "ser2net.conf")
    assert maps["ser2net-3005"]["serial"]["baudrate"] == 19200, (maps, warns)
    print("ser2net.conf: DEFAULT lines, RS485CONF, -LOCAL, a missing TRACEFILE, buffer "
          "sizes, unknown options, no device, remctl, a continued last line  OK")


def test_numbers():
    """A digit of another script, or a number int() refuses: a note with the value (or the
    connection skipped), never an error of another kind."""
    for bad in ("²", "4²", "9" * 5000):
        _m, warns, _p = parse(conn(f"tcp,{bad}"))
        assert not _m and warns, bad[:9]
        for key, field in (("timeout", "timeout"), ("max-connections", "max-connections")):
            maps, warns, _p = parse(conn(extra=f"  options:\n    {key}: '{bad}'\n"))
            assert len(maps) == 1 and has(warns, f"{field} '", "ignored"), (bad[:9], key)
        for key in ("dev-to-net-bufsize", "chardelay-min"):
            assert len(parse(conn(extra=f"  options:\n    {key}: '{bad}'\n"))[0]) == 1, key
        maps, warns, _p = parse(conn(connector=f"serialdev,/dev/ttyS0,{bad}n81"))
        assert maps["c"]["serial"]["baudrate"] == 9600 and warns, bad[:9]
        maps, _w, _p = parse(f"DEFAULT:speed:{bad}\n2000:raw:{bad}:/dev/ttyS0:{bad}\n",
                             "ser2net.conf")
        assert maps["ser2net-2000"]["serial"]["baudrate"] == 9600, bad[:9]
    print("numbers with a digit of another script or thousands of digits: noted  OK")


def test_rotators_and_limits():
    text = """connections:
  a:
    accepter: tcp,4001
    connector: serialdev,/dev/ttyS0
  b:
    accepter: tcp,4002
    connector: serialdev,/dev/ttyS1
rotators:
  "a b":
    accepter: tcp,127.0.0.1,5001,extra
    connections: [a]
  a-b:
    accepter: tcp,5002
    connections: [b]
"""
    maps, warns, pools = parse(text)
    assert [p["name"] for p in pools] == ["a-b", "a-b-2"], pools
    assert (maps["a"]["network"]["pool"], maps["b"]["network"]["pool"]) == ("a-b", "a-b-2")
    assert "rotator a b: only the first listen address is imported: 127.0.0.1,5001" in warns
    refused("".join(f"ROTATOR:{5000 + i}:/dev/ttyS0\n" for i in range(1001)),
            "more than 1000 connections", "ser2net.conf")
    refused("".join(f"{2000 + i}:raw:0:/dev/ttyS{i}:\n" for i in range(1001)),
            "more than 1000 connections", "ser2net.conf")
    refused(conn(name="a") + "".join(f"rotator: &r{i}\n  accepter: tcp,{5000 + i}\n"
                                     "  connections: [*a]\n" for i in range(1001)),
            "more than 1000 connections")
    # the reader's nesting backstop: with a stack too small for _MAX_DEPTH levels, the
    # RecursionError is refused as a ConfigError too
    deep = "connection: &c\n" + "".join(" " * (i + 1) + "k:\n" for i in range(40))

    def depth():
        f, n = sys._getframe(), 0
        while f is not None:
            n, f = n + 1, f.f_back
        return n
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(depth() + 60)
    try:
        parse_ser2net_config(deep, "deep.yaml")
    except ConfigError as e:
        assert str(e) == "deep.yaml: nested too deeply to import", e
    else:
        raise AssertionError("a file nested past the stack was read")
    finally:
        sys.setrecursionlimit(limit)
    print("rotators: unique pool names, the accepter's notes; > 1000 rotators / ports "
          "refused; a RecursionError while reading is a ConfigError  OK")


# ------------------------------------------------------------------------------- fuzzing
REAL = [conn() + "  options:\n    banner: 'port \\p on \\d [\\B]\\r\\n'\n    kickolduser: true\n",
        """%YAML 1.1
---
define: &banner \\r\\nser2net port \\p device \\d [\\B]\\r\\n
defaults:
  speed:
    value: 19200
connections:
  one:
    accepter: telnet(rfc2217),tcp,127.0.0.1,2001
    connector: serialdev,/dev/ttyUSB0,115200n81,rtscts
    options:
      banner: *banner
      max-connections: 1
      remaddr: 10.0.0.0/8;192.168.1.5
  two:
    accepter: udp,ipv6n4,2002
    connector: serialdev,/dev/ttyUSB1,9600e71,xonxoff,dtr=off
    options:
      connback: 10.0.0.9,7000
      chardelay: true
      sendon: "\\r\\n"
  three:
    accepter: ssl(key=/etc/ser2net/k.pem,cert=/etc/ser2net/c.pem),tcp,2003
    connector: serialdev,//./COM3,4800 EVEN 7DATABITS 2STOPBITS
    enable: off
    options:
      trace-both: /var/log/s2n/\\p-\\Y.log
      trace-hexdump: true
rotators:
  pool:
    accepter: tcp,3000
    connections: [one, two]
""",
        "\n".join(["BANNER:b1:Welcome to \\p on \\d [\\s]\\r\\n", "TRACEFILE:t1:/tmp/\\p.log",
                   "DEVICE:usb:/dev/serial/by-id/usb-1", "DEFAULT:speed:19200",
                   "2000:raw:600:/dev/ttyS0:9600 NONE 1STOPBIT 8DATABITS XONXOFF b1",
                   "127.0.0.1,2001:telnet:0:usb:115200 EVEN RTSCTS remctl max-connections=2 \\",
                   "    tb=t1 hexdump", "udp,2002:raw:30:/dev/ttyS2:remaddr=10.0.0.1,7000",
                   "ROTATOR:3000:2000 127.0.0.1,2001", ""])]
TOKENS = ["\n", ":", ",", "&", "*", "'", '"', "[", "]", "{", "}", "#", "-", "|", ">", "\\",
          "(", ")", "=", ";", "!", "%", "\t", " ", "  ", "65536", "0", "-1", "ipv6", "ssl,",
          "udp,", "telnet(rfc2217),", "remaddr=", "*(one)", "=(two)", "\\d", "\\p", "\\o",
          "\\Y", "\\x80", "é", "\ufeff", "\r", "---\n", "connection: &z\n", "DEFAULT:",
          "options:\n  ", "x" * 300, "\x00", "²", "9" * 5000]


SEEDS = 500


def damaged(r, text):
    s = list(text)
    for _ in range(r.randint(1, 8)):
        i, op = r.randrange(len(s) + 1), r.random()
        if op < 0.45:
            s[i:i] = list(r.choice(TOKENS))
        elif op < 0.75 and s:
            del s[i:i + r.randint(1, 6)]
        elif s:
            j, k = sorted((r.randrange(len(s)), r.randrange(len(s))))
            s[i:i] = s[j:k][:60]
    return "".join(s)


def test_fuzz():
    """Damaged files: a ConfigError or mappings that validate, never another exception.
    The importer takes the same file the same way (or refuses it with a reason: its edit
    rules are stricter), and an export of what was imported reads back the same."""
    imported = refused_n = strict = 0
    for seed in range(SEEDS):
        r = random.Random(seed)
        text = damaged(r, r.choice(REAL))
        filename = r.choice(["ser2net.yaml", "ser2net.conf", ""])
        try:
            try:
                maps, warns = parse_ser2net_config(text, filename)
            except ConfigError as e:
                assert str(e), "a refusal says why"
                refused_n += 1
                continue
            assert all(isinstance(w, str) and w for w in warns)
            configs = [MappingConfig.from_dict(d) for d in maps]
            for m in configs:
                m.validate()
            AppConfig(mappings=configs).validate()
            if not maps:
                continue
            imported += 1
            export = json.dumps({"mappings": [m.to_dict() for m in configs]}).encode()
            try:
                for m in configs:
                    m.validate_input()
            except ConfigError:
                strict += 1  # (the importer refuses it, with the mapping and the reason)
                for raw in (export, text.encode("utf-8")):
                    try:
                        parse_mappings_file(raw, filename)
                    except ConfigError as e:
                        assert str(e)
                    else:
                        raise AssertionError("the importer took what its edit rules refuse")
                continue
            back = parse_mappings_file(export, "export.json").mappings
            assert [m.to_dict() for m in back] == [m.to_dict() for m in configs]
            if not text.lstrip("\ufeff \t\r\n").startswith(("{", "[")):
                plan = parse_mappings_file(text.encode("utf-8"), filename)
                same = ("id",)
                assert [{k: v for k, v in m.to_dict().items() if k not in same}
                        for m in plan.mappings] == \
                    [{k: v for k, v in m.to_dict().items() if k not in same} for m in configs]
        except Exception as e:
            raise AssertionError(f"seed {seed}: {type(e).__name__}: {e}\n{text!r}") from e
    assert imported > SEEDS // 6 and refused_n > SEEDS // 12, (imported, refused_n)
    print(f"fuzz: {SEEDS} damaged files (seeds 0..{SEEDS - 1}): {imported} imported and validated "
          f"({strict} refused by the importer's edit rules, with the reason), {refused_n} "
          "refused with a reason, none crashed; exports read back the same  OK")


def main():
    test_accepters()
    test_connectors()
    test_options()
    test_values_and_references()
    test_connections_and_entries()
    test_defaults()
    test_v3_conf()
    test_numbers()
    test_rotators_and_limits()
    test_fuzz()
    print("\nPASS: classic ser2net import, the less common settings")


if __name__ == "__main__":
    main()
