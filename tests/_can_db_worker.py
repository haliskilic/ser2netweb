"""Stand-in parser processes for tests/can/test_can_dbc.py (dbc.load(..., _target=...)).

Each one runs through ``dbc.serve()``, as the real parser does, so the limits the parser
process lowers for itself (RLIMIT_CPU, RLIMIT_AS) hold for them too."""
from __future__ import annotations

import os
import sys
import time

from ser2netweb.can.decode import dbc


def _sleep(data: bytes, fmt: str, lim: dbc.Limits) -> dict:
    time.sleep(120)
    return {}


def _spin(data: bytes, fmt: str, lim: dbc.Limits) -> dict:
    n = 0
    while n >= 0:
        n += 1
    return {}


def _hog(data: bytes, fmt: str, lim: dbc.Limits) -> dict:
    chunks = []
    for _ in range(64):                   # 1 GB at most: a limit stops it long before
        chunks.append(bytearray(16 << 20))
    return {"messages": [], "warnings": [f"allocated {len(chunks) * 16} MB"]}


def _env(data: bytes, fmt: str, lim: dbc.Limits) -> dict:
    facts = [f"isolated={sys.flags.isolated}", f"dont_write_bytecode={sys.dont_write_bytecode}",
             f"cwd={os.getcwd()}"]
    return {"messages": [], "warnings": facts + sorted(os.environ)}


def sleep() -> int:
    return dbc.serve(_sleep)


def spin() -> int:
    return dbc.serve(_spin)


def hog() -> int:
    return dbc.serve(_hog)


def env() -> int:
    return dbc.serve(_env)
