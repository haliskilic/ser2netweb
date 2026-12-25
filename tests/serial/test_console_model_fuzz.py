"""The console's sequence model (ser2netweb/sequences/model.py) under seeded fuzz, and the
validation the other tests don't reach:

  * round trip: random valid commands and sequences (every step type, key, line ending,
    parameter kind, error pattern) read back from their to_dict() equal, also as library
    items (parse_item), and compile with valid values in every console encoding;
  * mutation: a valid item with a part replaced by junk (wrong types, NaN, huge numbers,
    long texts, control characters, unknown fields, parts removed) is refused with a
    SequenceError naming a part, or read; nothing else is ever raised, and what is read
    reads the same again;
  * parameter values: random values per kind against check_value / resolve_params (a
    wrong type, too long, control characters, each kind's form);
  * hex: random bytes written with separators, case and 0x read back; odd or non-hex
    digits refused;
  * the table of what is refused, with the path and message of each (lengths, types,
    names, kinds, choices, limits, placeholders, the encoding), substitute's braces and
    a missing value, the preview of a BREAK and a note.

Run: python3 tests/serial/test_console_model_fuzz.py
"""
from __future__ import annotations

import copy
import ipaddress
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.config import CONSOLE_ENCODINGS
from ser2netweb.sequences import model
from ser2netweb.sequences.model import SequenceError

SEED = int(os.environ.get("SER2NETWEB_FUZZ_SEED", "20261218"))
ROUNDS = 300
KEY_NAMES = sorted(model.KEYS)


# ------------------------------------------------------------------ generators
def _word(r: random.Random, lo: int = 1, hi: int = 12, alphabet: str = "") -> str:
    alphabet = alphabet or "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 =:-.ışğüöçé"
    s = "".join(r.choice(alphabet) for _ in range(r.randint(lo, hi))).strip()
    return s or "x"


def _ident(r: random.Random) -> str:
    return r.choice("abcdefghijklmnopqrstuvwxyz_") + _word(r, 0, 8, "abcdefghij0123456789_")


def _value(r: random.Random, kind: str, choices=()) -> str:
    """A valid value of `kind`."""
    if kind == "integer":
        return r.choice(["", "+", "-"]) + str(r.randint(0, 10 ** r.randint(1, 12)))
    if kind == "ipv4":
        return str(ipaddress.IPv4Address(r.getrandbits(32)))
    if kind == "mac":
        sep = r.choice(":-")
        return sep.join(f"{r.getrandbits(8):02{r.choice('xX')}}" for _ in range(6))
    if kind == "hex":
        return r.choice(["", "0x"]) + "".join(r.choice("0123456789abcdefABCDEF")
                                              for _ in range(r.randint(1, 16)))
    if kind == "choice":
        return r.choice(list(choices))
    return _word(r, 1, 40)


def gen_param(r: random.Random, name: str) -> dict:
    kind = r.choice(model.PARAM_KINDS)
    d: dict = {"name": name}
    if kind != "text":
        d["kind"] = kind
    choices = []
    if kind == "choice" or r.random() < 0.2:
        choices = list(dict.fromkeys(_word(r, 1, 10) for _ in range(r.randint(1, 5))))
        d["choices"] = choices
    if r.random() < 0.4:
        d["label"] = _word(r, 1, 30)
    if r.random() < 0.5:
        d["default"] = _value(r, kind, choices)
    if r.random() < 0.3:
        d["pattern"] = r.choice([r"\d+", r"[a-z]{2}\d", r".*", r"(?i)x+"])
    return d


def _with_params(r: random.Random, names: list[str], text: str) -> str:
    if names and r.random() < 0.5:
        text += " {" + r.choice(names) + "}"
    if r.random() < 0.2:
        text += " {{literal}}"
    return text


def gen_step(r: random.Random, names: list[str]) -> dict:
    t = r.choice(model.STEP_TYPES)
    d: dict = {"type": t}
    if t == "send":
        what = r.choice(["text", "text", "hex", "key", "empty"])
        if what == "text":
            d["text"] = _with_params(r, names, _word(r))
            if r.random() < 0.2:
                d["text"] += "\n" + _word(r)     # (two lines: one step)
        elif what == "empty":
            d["text"] = ""
        elif what == "hex":
            d["hex"] = " ".join(f"{r.getrandbits(8):02x}" for _ in range(r.randint(1, 8)))
        else:
            d["key"] = r.choice(KEY_NAMES)
        if r.random() < 0.3:
            d["eol"] = r.choice(list(model.LINE_ENDINGS))
        if r.random() < 0.3:
            d["echo"] = r.random() < 0.5
    elif t in ("wait", "verify"):
        if r.random() < 0.5:
            d["regex"] = _with_params(r, names, r.choice([r"=> $", r"ip=\d+", r"a{2}b",
                                                          r"(?m)^ok\r?$"]))
        else:
            d["text"] = _with_params(r, names, _word(r))
        if r.random() < 0.5:
            d["timeout_s"] = r.choice([0.1, 1, 2.5, 30, 3600])
    elif t == "line":
        d.update(r.choice([{"action": r.choice(["Reset", "Önyükleme 1"])},
                           {"set": "dtr off, rts on, 100 ms, rts off"}]))
    else:
        d["seconds"] = r.choice([0, 0.0, 0.25, 1, 3600])
    if r.random() < 0.2:
        d["note"] = _word(r, 1, 50)
    return d


def gen_sequence(r: random.Random) -> dict:
    names = list(dict.fromkeys(_ident(r) for _ in range(r.randint(0, 4))))
    d: dict = {"kind": "sequence", "name": _word(r, 1, 40)}
    if r.random() < 0.3:
        d["description"] = _word(r, 1, 100)
    for key, values in (("eol", list(model.LINE_ENDINGS)), ("char_delay_ms", [0, 5, 1000]),
                        ("line_delay_ms", [0, 10.5, 10000]), ("echo", [True, False]),
                        ("echo_timeout_s", [0.1, 2, 3600]), ("timeout_s", [0.1, 10, 3600])):
        if r.random() < 0.4:
            d[key] = r.choice(values)
    if r.random() < 0.5:
        d["errors"] = [{"text": _word(r)} if r.random() < 0.5 else {"regex": "## Error.*"}
                       for _ in range(r.randint(1, 3))]
    if names:
        d["params"] = [gen_param(r, n) for n in names]
    d["steps"] = [gen_step(r, names) for _ in range(r.randint(1, 8))]
    return d


def gen_command(r: random.Random) -> dict:
    d: dict = {"kind": "command", "name": _word(r, 1, 40)}
    what = r.choice(["text", "hex", "key"])
    if what == "text":
        d["text"] = _word(r)
    elif what == "hex":
        d["hex"] = r.choice(["", "0x"]) + "".join(f"{r.getrandbits(8):02X}"
                                                  for _ in range(r.randint(1, 6)))
    else:
        d["key"] = r.choice([k for k in KEY_NAMES if k != model.BREAK_KEY])
    if r.random() < 0.3:
        d["eol"] = r.choice(list(model.LINE_ENDINGS))
    if r.random() < 0.3:
        d["repeat_s"] = r.choice([0.1, 1, 2.5, 86400])
    if r.random() < 0.3:
        d["description"] = _word(r, 1, 100)
    return d


def _values(r: random.Random, seq: model.Sequence) -> dict:
    return {p.name: _value(r, p.kind, p.choices) for p in seq.params
            if not p.default or r.random() < 0.5}


def _fail(seed_note: str, raw, e: BaseException) -> AssertionError:
    return AssertionError(f"{seed_note}: {type(e).__name__}: {e}\n"
                          f"input: {json.dumps(raw, default=repr)[:2000]}")


# ------------------------------------------------------------------ round trip
def test_round_trip():
    """Random valid items read back from to_dict() equal; they compile with valid values
    in every console encoding (or are refused for a character the encoding lacks); the
    preview of each action has the bytes a send sends."""
    r = random.Random(SEED)
    compiled = refused_enc = 0
    for i in range(ROUNDS):
        note = f"seed {SEED} round {i}"
        raw = gen_sequence(r) if r.random() < 0.7 else gen_command(r)
        try:
            item = model.parse_item(raw)
            again = model.parse_item({"kind": model.item_kind(item), **item.to_dict()})
            assert again == item, f"{note}: {item} != {again}"
            assert model.parse_item(json.loads(json.dumps(item.to_dict()))) == item
            seq = item if isinstance(item, model.Sequence) else item.as_sequence()
            values = model.resolve_params(seq, _values(r, seq))
            assert set(values) == {p.name for p in seq.params}
            enc = r.choice(CONSOLE_ENCODINGS)
            try:
                actions = model.compile_sequence(seq, values, enc)
            except SequenceError as e:
                assert ".text" in e.path and enc in e.message, (note, e)
                refused_enc += 1
                continue
            compiled += 1
            assert [a.index for a in actions] == list(range(len(seq.steps)))
            for a, step in zip(actions, seq.steps):
                p = a.preview()
                assert p["type"] == step.type and p["index"] == a.index
                if step.type == "send":
                    sent = bytes.fromhex(p["bytes"]) if p["bytes"] else b""
                    if step.key == model.BREAK_KEY:
                        assert p.get("break") is True and sent == b""
                    elif step.key:
                        assert sent == model.KEYS[step.key]
                    elif step.hex:
                        assert sent == model.hex_bytes(step.hex)
                    else:
                        eol = model.LINE_ENDINGS[step.eol or seq.eol]
                        assert sent.endswith(eol) and sent.count(eol) >= len(a.lines) \
                            if eol else True, (note, p)
                elif step.type in ("wait", "verify"):
                    assert a.timeout == (step.timeout_s if step.timeout_s is not None
                                         else seq.timeout_s)
                if step.note:
                    assert p["note"] == step.note
        except AssertionError:
            raise
        except Exception as e:
            raise _fail(note, raw, e) from e
    assert compiled > ROUNDS // 2, compiled
    print(f"round trip: {ROUNDS} random items read back equal, {compiled} compiled in a "
          f"random console encoding ({refused_enc} refused a character), seed {SEED}  OK")


# ------------------------------------------------------------------ mutation
JUNK = [None, True, False, 0, -1, 1.5, float("nan"), float("inf"), 10 ** 400, "", " ",
        "x" * 5000, "\x00\x1b[2J", "{nope}", "{{", "}}", [], [1, "a"], {}, {"a": 1},
        "ctrl-z", "CTRL-A", "break", "cr", "0x", "zz", "1e999", "日本語", "\ud800"]


def _paths(obj, prefix=()):
    yield prefix
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _paths(v, prefix + (k,))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _paths(v, prefix + (i,))


def _mutate(r: random.Random, raw: dict) -> dict:
    out = copy.deepcopy(raw)
    for _ in range(r.randint(1, 3)):
        paths = [p for p in _paths(out) if p]
        path = r.choice(paths)
        parent = out
        for k in path[:-1]:
            parent = parent[k]
        last = path[-1]
        how = r.random()
        if how < 0.15 and isinstance(parent, dict):
            del parent[last]
        elif how < 0.25 and isinstance(parent, dict):
            parent[r.choice(["bogus", "id", "kind", "type", "steps", "Name"])] = r.choice(JUNK)
        elif how < 0.3 and isinstance(parent, list):
            parent.extend(copy.deepcopy(parent[:1]) * r.choice([1, 600]))
        else:
            parent[last] = copy.deepcopy(r.choice(JUNK))
    return out


def test_mutations():
    """A valid item with parts replaced by junk: a SequenceError naming a part, or an item
    that reads the same again; never another exception (a TypeError, a KeyError ...)."""
    r = random.Random(SEED + 1)
    refused = read = 0
    paths: set[str] = set()
    for i in range(ROUNDS * 4):
        note = f"seed {SEED + 1} round {i}"
        raw = _mutate(r, gen_sequence(r) if r.random() < 0.7 else gen_command(r))
        try:
            item = model.parse_item(raw)
        except SequenceError as e:
            assert e.message and str(e).endswith(e.message), (note, e)
            paths.add(e.path.split("[")[0].split(".")[0])
            refused += 1
            continue
        except Exception as e:
            raise _fail(note, raw, e) from e
        read += 1
        try:
            assert model.parse_item({"kind": model.item_kind(item), **item.to_dict()}) == item
            seq = item if isinstance(item, model.Sequence) else item.as_sequence()
            values = model.resolve_params(seq, _values(r, seq))
            model.compile_sequence(seq, values, r.choice(CONSOLE_ENCODINGS))
        except SequenceError:
            pass
        except Exception as e:
            raise _fail(note, raw, e) from e
    assert refused > ROUNDS and read > ROUNDS // 10, (refused, read)
    assert {"steps", "name", "params", "kind"} <= paths, paths
    print(f"mutations: {ROUNDS * 4} junk items, {refused} refused with a path "
          f"({', '.join(sorted(paths))}), {read} read and read again the same, "
          f"seed {SEED + 1}  OK")


def test_param_values():
    """Random values per kind: a valid one is kept as it is; a wrong type, a long value,
    control characters or a value not of the kind are refused at params.<name>."""
    r = random.Random(SEED + 2)
    for i in range(ROUNDS):
        kind = r.choice(model.PARAM_KINDS)
        choices = ["a", "b c"] if kind == "choice" else []
        p = model.Param("v", kind=kind, choices=choices)
        good = _value(r, kind, choices)
        assert model.check_value(p, good) == good, (kind, good)
        for bad in (good + "\n", "\x7f" + good, good + "\t", "x" * 257, [good], {"v": 1},
                    True, None):
            try:
                model.check_value(p, bad)
                raise AssertionError(f"round {i}: {kind} accepted {bad!r}")
            except SequenceError as e:
                assert e.path == "params.v", e
    for kind, bad, words in (("integer", "1.5", "whole number"), ("integer", "", "whole"),
                             ("ipv4", "10.0.0.256", "IPv4"), ("ipv4", "::1", "IPv4"),
                             ("mac", "00:11:22:33:44", "MAC"),
                             ("mac", "00:11-22:33:44:55", "MAC"), ("hex", "0x", "hex digits"),
                             ("hex", "12g", "hex digits"), ("choice", "c", "one of a, b c")):
        try:
            model.check_value(model.Param("v", kind=kind, choices=["a", "b c"]), bad, "x.v")
            raise AssertionError(f"{kind} accepted {bad!r}")
        except SequenceError as e:
            assert e.path == "x.v" and words in e.message, (kind, bad, e)
    # numbers given as JSON numbers are read as their text (not a bool)
    assert model.check_value(model.Param("n", kind="integer"), 42) == "42"
    assert model.check_value(model.Param("n"), 2.5) == "2.5"
    try:
        model.check_value(model.Param("n", kind="integer"), 1.5)
        raise AssertionError("1.5 as an integer")
    except SequenceError as e:
        assert "whole number" in e.message
    try:
        model.check_value(model.Param("n"), True)
        raise AssertionError("a bool as a value")
    except SequenceError as e:
        assert e.message == "must be text", e
    try:
        model.check_value(model.Param("n"), "x" * 257)
        raise AssertionError("too long")
    except SequenceError as e:
        assert e.message == "is longer than 256 characters", e
    print(f"parameter values: {ROUNDS} random values per kind kept, their broken forms "
          "refused at params.<name>; numbers read as text, bools refused  OK")


def test_hex_fuzz():
    """hex_bytes reads random bytes back from any spacing (spaces, ':', ',', '-'), case
    and an optional 0x; an odd count or a non-hex digit is refused (ValueError)."""
    r = random.Random(SEED + 3)
    for i in range(ROUNDS):
        data = bytes(r.getrandbits(8) for _ in range(r.randint(0, 40)))
        digits = [f"{b:02x}" if r.random() < 0.5 else f"{b:02X}" for b in data]
        text = "".join(d + r.choice(["", " ", ":", ",", "-", " - ", "\t"]) for d in digits)
        if r.random() < 0.3:
            text = r.choice(["0x", "0X"]) + text
        text = r.choice(["", " "]) + text + r.choice(["", "\n"])
        assert model.hex_bytes(text) == data, (i, text)
        if data:
            for bad in (text.strip() + "f", text.strip() + "g0", "zz" + text):
                try:
                    model.hex_bytes(bad)
                    raise AssertionError(f"round {i}: accepted {bad!r}")
                except ValueError as e:
                    assert "two hex digits per byte" in str(e)
    assert model.hex_bytes("") == b"" and model.hex_bytes("0x") == b""
    print(f"hex: {ROUNDS} random byte strings read back from any spacing / case / 0x, "
          "broken ones refused  OK")


# ------------------------------------------------------------------ the table
def _refused(fn, raw, path: str, words: str, *args) -> None:
    try:
        fn(raw, *args)
    except SequenceError as e:
        assert e.path == path and words in e.message, (raw, path, words, e.path, e.message)
        assert str(e) == (f"{path}: {e.message}" if path else e.message)
        return
    raise AssertionError(f"accepted: {raw!r}")


def _seq(**kw) -> dict:
    return {"name": "s", "steps": [{"type": "delay", "seconds": 0}], **kw}


def test_refusals():
    """What is refused, with the path of the part and why."""
    ps = model.parse_sequence
    long_desc = "d" * (model.DESCRIPTION_MAX + 1)
    for raw, path, words in (
            ([], "sequence", "must be a JSON object"),
            (_seq(description=5), "description", "must be text"),
            (_seq(description=long_desc), "description", "is longer than 500 characters"),
            (_seq(name=" \t "), "name", "must be 1 to 64 characters without control"),
            (_seq(name="a\x07b"), "name", "without control characters"),
            (_seq(echo="yes"), "echo", "must be true or false"),
            (_seq(eol="crlf\n"), "eol", "must be one of cr, lf, crlf, none"),
            (_seq(timeout_s=0), "timeout_s", "must be a number from 0.1 to 3600"),
            (_seq(char_delay_ms=float("nan")), "char_delay_ms", "must be a number from 0 to 1000"),
            (_seq(line_delay_ms=True), "line_delay_ms", "must be a number"),
            (_seq(errors={"text": "x"}), "errors", "must be a list"),
            (_seq(errors=[{"text": "x"}] * 17), "errors", "at most 16 are allowed"),
            (_seq(errors=["x"]), "errors[0]", "must be a JSON object"),
            (_seq(errors=[{"text": "a", "regex": "b"}]), "errors[0]", "needs a text or a regex"),
            (_seq(errors=[{}]), "errors[0]", "needs a text or a regex (one of them)"),
            (_seq(errors=[{"text": "x", "note": "n"}]), "errors[0]", "unknown fields: note"),
            (_seq(errors=[{"regex": "E{code}"}]), "errors", "an error pattern can't use "
                                                            "parameters"),
            (_seq(steps=[{"type": "delay", "seconds": 0}] * 501), "steps", "at most 500"),
            (_seq(steps=[]), "steps", "a sequence needs at least one step"),
            (_seq(steps=["send"]), "steps[0]", "must be a JSON object"),
            (_seq(steps=[{"type": "sleep"}]), "steps[0].type", "must be one of send, wait"),
            (_seq(steps=[{"type": "delay"}]), "steps[0].seconds", "a delay needs its seconds"),
            (_seq(steps=[{"type": "delay", "seconds": 0, "x": 1}]), "steps[0]",
             "unknown fields: x"),
            (_seq(steps=[{"type": "send", "hex": "1g"}]), "steps[0].hex", "is not hex bytes"),
            (_seq(steps=[{"type": "send", "hex": "123"}]), "steps[0].hex", "two hex digits"),
            (_seq(steps=[{"type": "send", "text": "a", "hex": "00"}]), "steps[0]",
             "needs exactly one of text, hex or key"),
            (_seq(steps=[{"type": "send"}]), "steps[0]", "needs exactly one of"),
            (_seq(steps=[{"type": "send", "key": "ctrl-1"}]), "steps[0].key",
             "must be one of ctrl-a .. ctrl-z"),
            (_seq(steps=[{"type": "send", "text": "x", "echo": 1}]), "steps[0].echo",
             "must be true or false"),
            (_seq(steps=[{"type": "wait", "text": "x", "regex": "y"}]), "steps[0]",
             "needs a text or a regex"),
            (_seq(steps=[{"type": "wait", "text": "x", "timeout_s": 3601}]),
             "steps[0].timeout_s", "from 0.1 to 3600"),
            (_seq(steps=[{"type": "wait", "text": "x", "note": "n" * 201}]),
             "steps[0].note", "is longer than 200"),
            (_seq(steps=[{"type": "send", "text": "{ip}"}]), "steps[0].text",
             "uses {ip}, which is no parameter"),
            (_seq(params=[{"name": "a"}], steps=[{"type": "verify", "regex": "{a}{b}"}]),
             "steps[0].regex", "uses {b}, which is no parameter"),
            (_seq(params={"name": "a"}), "params", "must be a list"),
            (_seq(params=[{"name": f"p{i}"} for i in range(33)]), "params", "at most 32"),
            (_seq(params=[{"name": "a"}, {"name": "a"}]), "params",
             "two parameters have the same name"),
            (_seq(params=["a"]), "params[0]", "must be a JSON object"),
            (_seq(params=[{"name": "1a"}]), "params[0].name", "must be a letter or '_'"),
            (_seq(params=[{"name": "a" * 33}]), "params[0].name", "is longer than 32"),
            (_seq(params=[{"name": "a", "kind": "float"}]), "params[0].kind",
             "must be one of text, integer, ipv4, mac, hex, choice"),
            (_seq(params=[{"name": "a", "choices": "x,y"}]), "params[0].choices",
             "must be a list of at most 64 texts"),
            (_seq(params=[{"name": "a", "choices": ["x", ""]}]), "params[0].choices",
             "at most 64 texts"),
            (_seq(params=[{"name": "a", "choices": ["x"] * 65}]), "params[0].choices",
             "at most 64"),
            (_seq(params=[{"name": "a", "kind": "choice"}]), "params[0].choices",
             "a choice needs its choices"),
            (_seq(params=[{"name": "a", "kind": "ipv4", "default": "10.0.0"}]),
             "params[0].default", "must be an IPv4 address"),
            (_seq(params=[{"name": "a", "pattern": "x" * 501}]), "params[0].pattern",
             "is longer than 500"),
            (_seq(params=[{"name": "a", "unit": "V"}]), "params[0]", "unknown fields: unit"),
            (_seq(color="red"), "sequence", "unknown fields: color")):
        _refused(ps, raw, path, words)
    # with a path (a REST body's "sequence": {...}) every part is under it
    _refused(ps, _seq(steps=[{"type": "sleep"}]), "sequence.steps[0].type", "must be one of",
             "sequence")
    _refused(ps, "x", "sequence", "must be a JSON object", "sequence")
    _refused(ps, {"name": "s", "steps": [{"type": "wait", "regex": "a" * 4096}] * 17},
             "body", "longer than 65536 characters together", "body")
    pc = model.parse_command
    for raw, path, words in (
            ({"name": "c", "text": "{x}"}, "text", "a command can't use parameters"),
            ({"name": "c", "hex": "{x}"}, "hex", "a command can't use parameters"),
            ({"name": "c", "key": "break", "repeat_s": 1}, "repeat_s",
             "a serial BREAK is not repeated"),
            ({"name": "c", "text": "x", "repeat_s": 0.01}, "repeat_s", "from 0.1 to 86400"),
            ({"name": "c", "text": "x", "repeat_s": "5"}, "repeat_s", "must be a number"),
            ({"name": "c", "text": "x", "steps": []}, "command", "unknown fields: steps"),
            ({"text": "x"}, "name", "must be 1 to 64 characters"),
            (["c"], "command", "must be a JSON object")):
        _refused(pc, raw, path, words)
    _refused(pc, {"name": "c", "hex": "0g"}, "command.hex", "is not hex bytes", "command")
    pi = model.parse_item
    _refused(pi, {"kind": "macro", "name": "m"}, "kind", "must be one of command, sequence")
    _refused(pi, {"kind": "macro"}, "items[2].kind", "must be one of", "items[2]")
    _refused(pi, 7, "item", "must be a JSON object")
    assert isinstance(pi({"name": "n", "text": "x"}), model.Command), "no steps: a command"
    assert isinstance(pi({"name": "n", "steps": [{"type": "delay", "seconds": 1}]}),
                      model.Sequence), "steps: a sequence"
    # an absent value and null read as the default
    seq = ps(_seq(description=None, eol=None, echo=None, timeout_s=None, errors=None,
                  params=None))
    assert (seq.description, seq.eol, seq.echo, seq.timeout_s, seq.errors, seq.params) == \
        ("", "cr", False, 10.0, [], [])
    cmd = pc({"name": "c", "text": "x", "repeat_s": 0})
    assert cmd.repeat_s == 0 and cmd.eol == "" and cmd.as_sequence().eol == "cr"
    print("refusals: every part's path and message (types, lengths, names, kinds, choices, "
          "limits, placeholders, unknown fields), under a given path too  OK")


def test_resolve_and_compile():
    """resolve_params: an object of values only, unknown names refused, a missing value
    from its default; compile_sequence: hex filled from a value that is no hex, a
    character the console encoding lacks; substitute's braces; the preview."""
    seq = model.parse_sequence({
        "name": "c", "params": [{"name": "h", "default": "zz"}, {"name": "t", "default": "ok"}],
        "steps": [{"type": "send", "hex": "aa {h}", "note": "the header"},
                  {"type": "send", "key": "break"},
                  {"type": "send", "text": "{t}\r\nsecond", "eol": "crlf", "echo": True},
                  {"type": "wait", "regex": "v={t}.$"}]})
    for given, path, words in (([], "params", "must be an object of parameter values"),
                               ("h=1", "params", "must be an object"),
                               ({"x": "1", "y": "2"}, "params", "not a parameter of “c”: x, y")):
        _refused(lambda g: model.resolve_params(seq, g), given, path, words)
    assert model.resolve_params(seq, None) == {"h": "zz", "t": "ok"}
    bare = model.parse_sequence({"name": "b", "errors": [{"text": "E1"}, {"regex": "E2.*"}],
                                 "params": [{"name": "ip", "kind": "ipv4", "pattern": r"10\..*"},
                                            {"name": "n", "default": "1"}],
                                 "steps": [{"type": "send", "text": "{ip} {n}"}]})
    for given in ({}, {"ip": ""}, {"ip": None, "n": "2"}):
        _refused(lambda g: model.resolve_params(bare, g), given, "params.ip", "needs a value")
    values = model.resolve_params(bare, {"ip": "10.1.1.1"})
    assert model.pattern_checks(bare, values) == [("ip", r"10\..*", "10.1.1.1")]
    assert model.pattern_checks(bare, {"n": "1"}) == [], "a value not given is not checked"
    assert model.compile_errors(bare) == [("E1", ""), ("", "E2.*")]
    assert model.resolve_params(seq, {"h": "", "t": None}) == {"h": "zz", "t": "ok"}
    _refused(lambda v: model.compile_sequence(seq, v), {"h": "zz", "t": "ok"}, "steps[0].hex",
             "'aa zz': is not hex bytes")
    acts = model.compile_sequence(seq, {"h": "0B", "t": "ç.k"}, "cp857")
    assert acts[0].data == b"\xaa\x0b" and acts[0].preview() == {
        "index": 0, "type": "send", "shown": "hex aa 0b", "bytes": "aa 0b", "note": "the header"}
    assert acts[1].brk and acts[1].preview() == {"index": 1, "type": "send", "shown": "BREAK",
                                                 "bytes": "", "break": True}
    assert acts[2].lines == ["ç.k".encode("cp857"), b"second"] and acts[2].eol == b"\r\n"
    assert acts[2].echo and acts[2].texts == ["ç.k", "second"]
    assert acts[2].preview()["bytes"] == (b"\x87.k\r\nsecond\r\n").hex(" ")
    assert acts[3].regex == r"v=ç\.k.$" and acts[3].preview() == {
        "index": 3, "type": "wait", "shown": r"wait /v=ç\.k.$/"}
    _refused(lambda v: model.compile_sequence(seq, v, "iso-8859-1"), {"h": "00", "t": "ş"},
             "steps[2].text", "'ş' can't be sent in the encoding iso-8859-1")
    # ... the character named also when it is on a later line of the text
    later = model.parse_sequence({"name": "l", "steps": [{"type": "send",
                                                          "text": "abc\nxyş\r\nend"}]})
    _refused(lambda v: model.compile_sequence(later, v, "iso-8859-1"), {}, "steps[0].text",
             "'ş' can't be sent in the encoding iso-8859-1")
    assert model.substitute("{{a}} {a} }}", {"a": "x"}) == "{a} x }}"
    assert model.substitute("{a}{b}", {"a": "."}, quote=lambda v: f"<{v}>",
                            missing=lambda n: n.upper()) == "<.><B>"
    try:
        model.substitute("{zz}", {})
        raise AssertionError("a missing value")
    except KeyError as e:
        assert e.args == ("zz",)
    assert model.placeholders("{{a}} {b} {c_1} {9x} {}") == {"b", "c_1"}
    assert model.item_kind(seq) == "sequence"
    assert model.item_kind(model.Command("c", text="x")) == "command"
    cmd = model.parse_command({"name": "c", "description": "d", "hex": "01", "eol": "lf",
                               "repeat_s": 2})
    assert cmd.to_dict() == {"name": "c", "description": "d", "hex": "01", "eol": "lf",
                             "repeat_s": 2}
    assert model.regexes(seq) == [("steps[3].regex", "v=x.$")]
    print("resolve / compile: values checked, hex filled from a value refused, an encoding "
          "without a character refused, substitute's braces / quote / missing, previews  OK")


def main() -> None:
    test_round_trip()
    test_mutations()
    test_param_values()
    test_hex_fuzz()
    test_refusals()
    test_resolve_and_compile()
    print("\nPASS: the console's sequence model, fuzzed")


if __name__ == "__main__":
    main()
