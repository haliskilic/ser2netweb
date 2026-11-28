"""Helpers of the tests: where things are, and skipping a part with a "SKIP ..." line on
standard output (the server repository's test runner lists those). An opt-in environment
variable turns a skip into a failure: SER2NETWEB_OPTIONAL_TESTS=1 (python-can must be
there), SER2NETWEB_VCAN_TESTS=1 (vcan0 must be there)."""
from __future__ import annotations

import os
import sys
import time
import unittest
from typing import Any, Callable

HERE = os.path.dirname(os.path.abspath(__file__))
PACKAGE_ROOT = os.path.dirname(HERE)
sys.path.insert(0, PACKAGE_ROOT)


_said: set = set()


def skip(test: unittest.TestCase, reason: str, env: str = "") -> None:
    """Skips the test, with one SKIP line per module and reason."""
    if env and os.environ.get(env) == "1":
        test.fail(f"{reason} ({env}=1 wants this part to run)")
    where = test.id().split(".")[0]
    if (where, reason) not in _said:
        _said.add((where, reason))
        print(f"SKIP {where}: {reason}", flush=True)
    raise unittest.SkipTest(reason)


def python_can(test: unittest.TestCase) -> Any:
    try:
        import can
    except ImportError:
        skip(test, "python-can is not installed (pip install python-can)",
             "SER2NETWEB_OPTIONAL_TESTS")
    return can


def until(predicate: Callable[[], Any], timeout: float = 15.0, what: str = "") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what or predicate}")
