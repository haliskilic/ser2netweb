"""Seeded fuzz of the Modbus gateway's parsers of untrusted input
(ser2netweb/engine/modbus_gateway.py): what MQTT writes (plain text and JSON requests) and
the register data a device answers.

  * parse_write_payload: any payload gives one coil state / one number, or ValueError
    with a message; generated numbers (decimal, 0x hex, fractions, exponents, signs,
    spaces) come back as the value they were made from;
  * parse_write_request: any payload gives a value or ValueError with a message; a valid
    "id" is put in the request even when the request is refused after it, an invalid
    one never; a coil takes only true/false/1/0;
  * decode_point: register data of any length gives the point's value or ValueError
    ("not enough data ..."), never another exception; _json_value turns NaN/inf to null;
  * plan_blocks: points with addresses / types the edits refuse are read alone, the
    others still in blocks.
A failure prints the seed: SER2NETWEB_FUZZ_SEED=<seed> repeats it.

Run: python3 tests/modbus/test_modbus_parse_fuzz.py
"""
from __future__ import annotations

import json
import math
import os
import random
import string
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb.config import MappingConfig
from ser2netweb.engine import modbus
from ser2netweb.engine.modbus_gateway import (_json_value, decode_point, parse_write_payload,
                                              parse_write_request, plan_blocks)

SEED = int(os.environ.get("SER2NETWEB_FUZZ_SEED") or 20261218)
ROUNDS = 3000


def _points(*specs):
    return MappingConfig.from_dict({"modbus_poll": {"points": [
        dict({"name": f"p{i}"}, **s) for i, s in enumerate(specs)]}}).modbus_poll.points


COIL, REG = _points({"fn": 1, "dtype": "bool", "writable": True},
                    {"fn": 3, "dtype": "int32", "writable": True})


def _number(rng):
    """(text, value) of a number in one of the forms MQTT writes may take."""
    sign = rng.choice(["", "+", "-"])
    kind = rng.randrange(4)
    if kind == 0:
        n = rng.randrange(0, 10**rng.randint(1, 12))
        return f"{sign}{n}", (-n if sign == "-" else n)
    if kind == 1:
        n = rng.randrange(0, 1 << rng.randint(1, 64))
        text = f"{sign}0{rng.choice('xX')}{n:x}"
        text = text.upper() if rng.random() < 0.3 and "X" in text else text
        return text, (-n if sign == "-" else n)
    if kind == 2:
        whole, frac = rng.randrange(0, 10**6), rng.randrange(0, 10**6)
        text = rng.choice([f"{whole}.{frac}", f".{frac}", f"{whole}."])
        return sign + text, float(sign + text)
    mant = f"{rng.randrange(0, 10**4)}.{rng.randrange(0, 10**3)}"
    text = f"{sign}{mant}{rng.choice('eE')}{rng.choice(['', '+', '-'])}{rng.randint(0, 30)}"
    return text, float(text)


def _junk(rng):
    kind = rng.randrange(5)
    if kind == 0:
        return bytes(rng.randrange(256) for _ in range(rng.randrange(0, 80)))
    if kind == 1:
        return "".join(rng.choice(string.printable) for _ in range(rng.randrange(0, 40))).encode()
    if kind == 2:
        return ("9" * rng.randint(60, 90)).encode()  # past the length limit
    if kind == 3:
        text, _v = _number(rng)
        i = rng.randrange(len(text) + 1)
        return (text[:i] + rng.choice(["_", " ", "x", "e", "..", "--", "0x", "ä"]) + text[i:]).encode()
    return rng.choice([b"[1]", b"[1, 2]", b'{"value": 1}', b"nan", b"inf", b"-", b"0x", b"1e",
                       b"", b"   ", b"true false", b"yes", b"\xff\xfe"])


def test_write_payload_fuzz():
    rng = random.Random(SEED)
    try:
        for _ in range(ROUNDS):
            text, value = _number(rng)
            pad = rng.choice(["", " ", "\t", "\n", " \r\n"])
            got = parse_write_payload((pad + text + pad).encode(), REG)
            assert got == value and type(got) is type(value), (text, got, value)

            word = rng.choice(["1", "0", "true", "false", "on", "off"])
            word = "".join(c.upper() if rng.random() < 0.5 else c for c in word)
            assert parse_write_payload(f" {word} ".encode(), COIL) is (word.lower() in
                                                                       ("1", "true", "on"))
            for point in (COIL, REG):
                junk = _junk(rng)
                try:
                    got = parse_write_payload(junk, point)
                except ValueError as e:
                    msg = str(e)
                    assert msg.startswith("not a number: " if point is REG else
                                          "a coil takes one state: "), msg
                    assert len(msg) < 200, f"a message that repeats the whole payload: {msg!r}"
                    continue
                assert (type(got) is bool) if point is COIL else type(got) in (int, float), got
    except BaseException:
        print(f"seed {SEED}")
        raise
    print(f"parse_write_payload: {ROUNDS} numbers, coil words and junk (seed {SEED})  OK")


def _json_thing(rng, depth=0):
    kind = rng.randrange(8 if depth < 3 else 5)
    if kind == 0:
        return rng.choice([True, False, None])
    if kind == 1:
        return rng.choice([0, 1, -1, 2, 1 << 63, -(1 << 63), (1 << 63) - 1, rng.randrange(-999, 999)])
    if kind == 2:
        return rng.choice([0.5, -1e308, 1e-9, 3.0])
    if kind == 3:
        return "".join(rng.choice(string.ascii_letters) for _ in range(rng.choice([0, 3, 64, 65])))
    if kind == 4:
        return rng.choice(["1", "true", "0x10", ""])
    if kind == 5:
        return [_json_thing(rng, depth + 1) for _ in range(rng.randrange(3))]
    keys = rng.sample(["value", "id", "Value", "extra", "unit"], rng.randrange(0, 4))
    return {k: _json_thing(rng, depth + 1) for k in keys}


_NO_JSON = object()


def _strict_json(payload: bytes):
    """What the payload is as strict JSON (no NaN / Infinity), else _NO_JSON."""
    def refuse(name):
        raise ValueError(name)
    try:
        return json.loads(payload.decode("utf-8"), parse_constant=refuse)
    except (ValueError, RecursionError):
        return _NO_JSON


def _valid_id(rid):
    return ((isinstance(rid, str) and len(rid) <= 64)
            or (isinstance(rid, int) and not isinstance(rid, bool) and abs(rid) < 1 << 63))


def test_write_request_fuzz():
    rng = random.Random(SEED + 1)
    try:
        for _ in range(ROUNDS):
            if rng.random() < 0.7:
                doc = {}
                if rng.random() < 0.8:
                    doc["value"] = _json_thing(rng)
                if rng.random() < 0.5:
                    doc["id"] = _json_thing(rng)
                if rng.random() < 0.1:
                    doc["extra"] = 1
                payload = json.dumps(doc).encode()
            elif rng.random() < 0.5:
                doc = _json_thing(rng)
                payload = json.dumps(doc).encode()
            else:
                payload = _junk(rng) if rng.random() < 0.8 else rng.choice(
                    [b'{"value": NaN}', b'{"value": Infinity}', b"[" * 5000 + b"]" * 5000,
                     b'{"value": -Infinity, "id": "a"}'])
                doc = _strict_json(payload)
            for point in (COIL, REG):
                request: dict = {}
                try:
                    got = parse_write_request(payload, point, request)
                except ValueError as e:
                    assert str(e), "a refusal without a message"
                    if isinstance(doc, dict) and "id" in doc and _valid_id(doc["id"]):
                        assert request == {"id": doc["id"]}, (doc, request)
                    else:
                        assert request == {}, (payload[:80], request)
                    if doc is not _NO_JSON and not isinstance(doc, dict):
                        assert str(e) == 'a JSON request is an object: {"value": …, "id": …}'
                    continue
                assert isinstance(doc, dict) and set(doc) <= {"value", "id"}, doc
                assert request == ({"id": doc["id"]} if "id" in doc else {}), (doc, request)
                if point is COIL:
                    assert type(got) is bool and got == (doc["value"] in (True, 1)), (doc, got)
                else:
                    assert got == doc["value"] or (got != got), (doc, got)
    except BaseException:
        print(f"seed {SEED}")
        raise
    print(f"parse_write_request: {ROUNDS} JSON requests and junk (seed {SEED})  OK")


def test_decode_point_any_length():
    rng = random.Random(SEED + 2)
    specs = [{"fn": 3, "dtype": d, "word_order": o}
             for d in ("uint16", "int16", "uint32", "int32", "float32", "int64", "uint64", "float64")
             for o in ("ABCD", "CDAB", "BADC", "DCBA")]
    specs += [{"fn": 3, "dtype": "string", "length": n, "word_order": o}
              for n in (1, 4, 10) for o in ("ABCD", "BADC")]
    specs += [{"fn": 4, "dtype": "bool", "bit": b} for b in (0, 7, 15)]
    points = _points(*specs)
    try:
        for p in points:
            need = 1 if p.dtype == "bool" else (p.length if p.dtype == "string"
                                                else modbus.dtype_registers(p.dtype))
            for _ in range(25):
                data = bytes(rng.randrange(256) for _ in range(rng.randrange(0, need * 2 + 4)))
                offset = rng.randrange(0, 3)
                try:
                    v = decode_point(p, data, offset)
                except ValueError as e:
                    assert str(e).startswith("not enough data"), e
                    assert len(data) - offset * 2 < need * 2, (p.dtype, len(data), offset)
                    continue
                assert len(data) - offset * 2 >= need * 2, (p.dtype, len(data), offset)
                if p.dtype == "string":
                    assert isinstance(v, str) and "\0" not in v and len(v) <= need * 2
                elif p.dtype == "bool":
                    assert v is bool(data[offset * 2:offset * 2 + 2][0 if p.bit >= 8 else 1]
                                     >> (p.bit % 8) & 1), (data, p.bit, v)
                else:
                    assert isinstance(v, (int, float))
    except BaseException:
        print(f"seed {SEED}")
        raise
    # a string that is too short for its length: refused, with the reason
    (s,) = _points({"fn": 3, "dtype": "string", "length": 3})
    try:
        decode_point(s, b"ABCD")
        raise AssertionError("a 2-register answer read as a 3-register string")
    except ValueError as e:
        assert str(e) == "not enough data for the string"
    assert decode_point(s, b"AB\0CDEF") == "AB" and decode_point(s, b"ABC D ") == "ABC D"
    assert _json_value(float("nan")) is None and _json_value(float("-inf")) is None
    assert _json_value(1.5) == 1.5 and _json_value("x") == "x" and _json_value(None) is None
    (f,) = _points({"fn": 3, "dtype": "float32"})
    assert math.isnan(decode_point(f, struct.pack(">f", float("nan"))))
    print(f"decode_point: every type / order / length / offset, value or 'not enough data' "
          f"(seed {SEED}); NaN/inf -> null  OK")


def test_plan_blocks_with_unusable_points():
    points = _points({"fn": 3, "address": 0}, {"fn": 3, "address": 1},
                     {"fn": 3, "address": 2}, {"fn": 3, "address": 3},
                     {"fn": 3, "address": 4}, {"fn": 3, "address": 5})
    points[1].address = True          # (a model built in code: a bool is no address)
    points[2].address = 0xFFFF        # one register past the end
    points[2].dtype = "uint32"
    points[3].dtype = "complex128"    # a type the edits refuse: no size
    points[4].address = -1
    got = [(b.start, b.count, [p.name for p in b.points], b.single)
           for b in plan_blocks(points, 10)]
    singles = sorted(names[0] for _s, _c, names, single in got if single)
    assert singles == ["p1", "p2", "p3", "p4"], got
    assert (0, 6, ["p0", "p5"], False) in got, got
    print("plan_blocks: bool / negative / past-the-end addresses and unknown types read "
          "alone; the others still in one block  OK")


def main():
    test_write_payload_fuzz()
    test_write_request_fuzz()
    test_decode_point_any_length()
    test_plan_blocks_with_unusable_points()
    print("\nPASS: Modbus gateway parsers under fuzz")


if __name__ == "__main__":
    main()
