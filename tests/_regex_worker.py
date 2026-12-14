"""Stand-in regex worker processes for tests/test_console_regex.py
(regexwork.Pool(target=...))."""
from __future__ import annotations

import sys


def dies() -> int:
    """Says it is ready, then ends at its first request (a crash)."""
    sys.stdout.write('{"ready": true}\n')
    sys.stdout.flush()
    sys.stdin.readline()
    return 3
