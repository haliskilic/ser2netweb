"""The Windows service's exe, and an exe run by hand: installing a staged release
(ser2netweb/updates/install/__init__.py has the files the processes hand to each other).
"""
from __future__ import annotations

import sys


def apply_update(data_dir: str, service_name: str = "") -> int:
    """--apply-update on this platform (see install.apply_update)."""
    print("ser2netweb: this build cannot install an update by itself", file=sys.stderr)
    return 1
