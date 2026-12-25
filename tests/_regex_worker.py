"""Stand-in regex worker processes for tests/serial/test_console_regex.py and
tests/serial/test_console_regex_worker.py (regexwork.Pool(target=...))."""
from __future__ import annotations

import sys


def dies() -> int:
    """Says it is ready, then ends at its first request (a crash)."""
    sys.stdout.write('{"ready": true}\n')
    sys.stdout.flush()
    sys.stdin.readline()
    return 3


def quits() -> int:
    """Ends before it says it is ready (a start that fails)."""
    return 4


def not_ready() -> int:
    """Says something other than that it is ready, then waits for its input to end."""
    sys.stdout.write('{"ready": false}\n')
    sys.stdout.flush()
    sys.stdin.read()
    return 0


def garbage() -> int:
    """Says it is ready, then answers every request with a line that is no JSON."""
    sys.stdout.write('{"ready": true}\n')
    sys.stdout.flush()
    for _line in sys.stdin:
        sys.stdout.write("this is no JSON\n")
        sys.stdout.flush()
    return 0
