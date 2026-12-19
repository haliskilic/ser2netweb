"""The clocks' fallbacks (ser2netweb/clock.py, ser2netweb/clockwatch.py):

  * clock.behind() with a backup whose name is no real time (copied by hand: month 13,
    hour 25): that backup is not counted, config.json's time and the release day are;
  * clockwatch's reference clock on a kernel without CLOCK_BOOTTIME: CLOCK_MONOTONIC, and
    without either: Python's monotonic clock (off Windows);
  * the boot id where /proc has none: "" (read once, kept).

Run: python3 tests/ops/test_clock_fallbacks.py
"""
from __future__ import annotations

import calendar
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import clock, clockwatch
from ser2netweb.config import ConfigStore

TMP = os.environ.get("TMPDIR") or None


def utc(*fields):
    return float(calendar.timegm((*fields, 0, 0, 0)))


def test_backup_name_that_is_no_time():
    d = tempfile.mkdtemp(prefix="s2n_clk_", dir=TMP)
    try:
        path = os.path.join(d, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        os.makedirs(os.path.join(d, "backups"))
        odd = "config-20261399T250000Z.json"  # matches the backup pattern, is no time
        with open(os.path.join(d, "backups", odd), "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        store = ConfigStore(path)
        assert store.backup_names() == [odd]
        config_time = utc(2026, 12, 1, 10, 0, 0)
        os.utime(path, (config_time, config_time))
        assert clock.behind(store, config_time - 3600) == ("config", config_time)
        assert clock.behind(store, config_time + 1) is None
        os.remove(path)
        assert clock.behind(store, utc(2009, 1, 1, 0, 0, 0)) == ("release", clock.FLOOR)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("clock.behind: a backup name that is no time is left out, not an error  OK")


def test_reference_clock_fallbacks():
    real = time.clock_gettime if hasattr(time, "clock_gettime") else None
    if real is None or not hasattr(time, "CLOCK_MONOTONIC"):
        print(f"SKIP: no clock_gettime here: the reference is {clockwatch.REFERENCE}")
        return
    boottime = getattr(time, "CLOCK_BOOTTIME", None)

    def no_boottime(clock_id):
        if boottime is not None and clock_id == boottime:
            raise OSError(22, "Invalid argument")
        return real(clock_id)

    def neither(clock_id):
        raise OSError(22, "Invalid argument")

    try:
        time.clock_gettime = no_boottime
        name, read = clockwatch._reference()
        assert name == "CLOCK_MONOTONIC", name
        a = read()
        assert isinstance(a, float) and read() >= a
        if sys.platform != "win32":
            time.clock_gettime = neither
            name, read = clockwatch._reference()
            assert (name, read) == ("monotonic", time.monotonic), name
    finally:
        time.clock_gettime = real
    assert clockwatch._tick_count() is None or sys.platform == "win32"
    assert clockwatch.steady() <= clockwatch.steady()
    print("reference clock: without CLOCK_BOOTTIME CLOCK_MONOTONIC, without both monotonic  OK")


def test_boot_id_without_proc():
    real_boot = clockwatch._boot

    def no_proc(*a, **k):
        raise FileNotFoundError(2, "No such file or directory", a[0])

    try:
        clockwatch._boot = None
        clockwatch.open = no_proc  # (the module's open: /proc is not there)
        assert clockwatch.boot_id() == ""
        del clockwatch.open
        assert clockwatch.boot_id() == "", "read once and kept"
        # a boot id that is no ASCII text (ValueError while decoding): "" too
        d = tempfile.mkdtemp(prefix="s2n_clk_", dir=TMP)
        odd = os.path.join(d, "boot_id")
        with open(odd, "wb") as fh:
            fh.write("b\u00f6\u00f6t-id".encode("utf-8"))
        real_open = open
        clockwatch._boot = None
        clockwatch.open = lambda _path, *a, **k: real_open(odd, *a, **k)
        try:
            assert clockwatch.boot_id() == ""
        finally:
            del clockwatch.open
            shutil.rmtree(d, ignore_errors=True)
    finally:
        clockwatch._boot = real_boot
    if os.path.exists("/proc/sys/kernel/random/boot_id"):
        clockwatch._boot = None
        bid = clockwatch.boot_id()
        assert len(bid) == 36 and bid.count("-") == 4, bid
        clockwatch._boot = real_boot
    print("boot id: \"\" without /proc (kept), the kernel's id where it has one  OK")


def main():
    test_backup_name_that_is_no_time()
    test_reference_clock_fallbacks()
    test_boot_id_without_proc()
    print("\nPASS: clock fallbacks")


if __name__ == "__main__":
    main()
