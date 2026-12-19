"""The one-file build's unpacked directory kept from temp cleaners (ser2netweb/standalone.py),
the parts test_standalone.py doesn't reach without a build:

  * touch_tree on a directory that is gone already: nothing refreshed, no error;
  * the shared lock waits for a cleaner's exclusive lock to go (POSIX), and gives up
    with a reason when it stays; keep_unpacked() then says it could not lock, and still
    refreshes;
  * the refresh thread really refreshes the access times every `every` seconds;
  * a second keep_unpacked() of the same directory gives the same line, no second thread.

Run: python3 tests/packaging/test_standalone_unpacked.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import standalone

TMP = os.environ.get("TMPDIR") or None


def _wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def _bundle(work):
    bundle = os.path.join(work, "_MEI0000c0ffee")
    os.makedirs(os.path.join(bundle, "ser2netweb"))
    page = os.path.join(bundle, "ser2netweb", "base.html")
    with open(page, "w", encoding="utf-8") as fh:
        fh.write("<html>")
    return bundle, page


def test_touch_tree_of_a_gone_directory():
    work = tempfile.mkdtemp(prefix="s2n_mei_", dir=TMP)
    try:
        gone = os.path.join(work, "_MEI_gone")
        assert standalone.touch_tree(gone) == 0
        assert not standalone.is_unpacked(gone)
        bundle, _page = _bundle(work)
        assert standalone.is_unpacked(bundle) and standalone.is_unpacked(bundle + os.sep)
        assert standalone.touch_tree(bundle) == 3  # the directory, its folder, the page
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("touch_tree: a gone directory refreshes nothing, raises nothing  OK")


def test_lock_waits_and_gives_up():
    if os.name != "posix":
        print("SKIP: the unpacked directory is locked on POSIX only (flock)")
        return
    import fcntl

    work = tempfile.mkdtemp(prefix="s2n_mei_", dir=TMP)
    standalone._kept.clear()
    try:
        bundle, page = _bundle(work)
        cleaner = os.open(bundle, os.O_RDONLY)  # systemd-tmpfiles scanning it: LOCK_EX
        fcntl.flock(cleaner, fcntl.LOCK_EX)
        box = {}

        def take():
            box["fd"] = standalone._lock_shared(bundle)

        th = threading.Thread(target=take)
        th.start()
        time.sleep(0.3)
        assert "fd" not in box, "took a shared lock beside an exclusive one"
        fcntl.flock(cleaner, fcntl.LOCK_UN)  # the scan is over
        th.join(5)
        assert "fd" in box, "the shared lock was not taken once the cleaner let go"
        os.close(box["fd"])
        print("shared lock: waits while a cleaner scans, taken once it is done  OK")

        # a cleaner that keeps it: given up after ~5 s, with the reason
        fcntl.flock(cleaner, fcntl.LOCK_EX)
        t0 = time.monotonic()
        note = standalone.keep_unpacked(bundle, every=3600)
        took = time.monotonic() - t0
        assert 4 < took < 15, took
        assert note == (f"standalone: unpacked in {bundle} — access times refreshed every 1 h "
                        f"(could not lock it: {bundle} stays locked by another process), so "
                        "temp cleaners leave it alone"), note
        assert bundle not in standalone._locks
        # asked again: the same line at once, no second wait or thread
        t0 = time.monotonic()
        assert standalone.keep_unpacked(bundle, every=3600) == note
        assert time.monotonic() - t0 < 0.5
        os.close(cleaner)
    finally:
        standalone._kept.clear()
        shutil.rmtree(work, ignore_errors=True)
    print("shared lock held by another process: given up after 5 s, said in the note  OK")


def test_refresh_thread_refreshes():
    work = tempfile.mkdtemp(prefix="s2n_mei_", dir=TMP)
    standalone._kept.clear()
    try:
        bundle, page = _bundle(work)
        old = (int(time.time()) - 30 * 86400) * 10**9
        os.utime(page, ns=(old, old))
        note = standalone.keep_unpacked(bundle, every=0.05)
        assert note.endswith("access times refreshed every 1.38889e-05 h, so temp cleaners "
                             "leave it alone"), note
        if os.name == "posix":
            assert " — locked, " in note and bundle in standalone._locks, note
        assert _wait_for(lambda: os.stat(page).st_atime_ns > old + 29 * 86400 * 10**9), \
            "the refresh thread did not refresh the page's access time"
        assert os.stat(page).st_mtime_ns == old, "the modification time moved"
        names = [t.name for t in threading.enumerate()]
        assert "ser2netweb-keep-unpacked" in names, names
    finally:
        fd = standalone._locks.pop(os.path.join(work, "_MEI0000c0ffee"), None)
        if fd is not None:
            os.close(fd)
        standalone._kept.clear()
        shutil.rmtree(work, ignore_errors=True)
    print("refresh thread: access times refreshed while it runs, modification times kept  OK")


def main():
    test_touch_tree_of_a_gone_directory()
    test_lock_waits_and_gives_up()
    test_refresh_thread_refreshes()
    print("\nPASS: standalone unpacked directory")


if __name__ == "__main__":
    main()
