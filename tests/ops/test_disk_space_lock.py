"""The disk-space checks (ser2netweb.storage) and the data directory's lock
(ser2netweb.datalock) where the disk or the lock file can't be read as usual.

Checked here (in-process):
  * history_room / check_history_space / check_space on a disk of a given size and free
    space (space() stood in for: a full disk is not made here): the floors and the
    archive's credit; a folder whose disk can't be read is "unknown", never an error;
  * folder_bytes of a folder that is not there is 0; usage() of a data folder adds the
    traces, the per-mapping logs and all.log* / audit.log*;
  * a lock file this account may only read (POSIX), one that takes no writes (Linux's
    /dev/full): the lock is still taken, without the process id, and released;
  * the elapsed-time clock where CLOCK_BOOTTIME can't be read: time.monotonic().

Run: python3 tests/ops/test_disk_space_lock.py
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import datalock, storage

GB = 1024 ** 3
MB = 1024 ** 2
POSIX = os.name == "posix"
ROOT = POSIX and os.geteuid() == 0


def with_disk(free: int, total: int):
    """storage.space() answering (free, total) for any path, for the block it guards."""
    class _Disk:
        def __enter__(self):
            self.saved = storage.space
            storage.space = lambda _path: (free, total)

        def __exit__(self, *exc):
            storage.space = self.saved
    return _Disk()


def test_history_space():
    total = 100 * GB
    floor = storage.history_floor(total)
    # 5% (capped at 1 GiB) + 2% headroom (capped at 288 MB)
    assert floor == GB + 288 * MB, floor
    with with_disk(floor + 10 * MB, total):
        assert storage.history_room("/x") == 10 * MB
        assert storage.history_room("/x", credit=5 * MB) == 15 * MB
        storage.check_history_space("/x")  # above the floor: fine
        try:
            storage.check_history_space("/x", resuming=True)  # (below the resume mark)
            raise AssertionError("resumed below the resume mark")
        except storage.LowSpace as e:
            assert "the traffic history keeps 1312 MB" in str(e), e
        storage.check_history_space("/x", resuming=True, credit=storage.history_resume(total))
    with with_disk(floor - 1, total):
        try:
            storage.check_history_space("/x")
            raise AssertionError("below the floor, but no LowSpace")
        except storage.LowSpace as e:
            assert e.errno == storage.errno.ENOSPC
    print("history space: room, credit, floor, resume mark  OK")


def test_unknown_disk():
    gone = os.path.join(tempfile.gettempdir(), "s2n-no-such-folder", "deeper")
    assert storage.space(gone) is None
    assert storage.history_room(gone) is None
    storage.check_history_space(gone)  # unknown: nothing raised
    storage.check_space(gone)
    assert storage.folder_bytes(gone) == 0
    u = storage.usage(gone)
    assert (u["free"], u["total"], u["floor"], u["traces"], u["logs"]) == \
        (None, None, None, 0, 0), u
    print("a disk that can't be read: unknown, never an error; sizes 0  OK")


def test_usage_counts_what_is_kept():
    d = tempfile.mkdtemp(prefix="s2n_usage_")
    try:
        for rel, size in (("traces/a-1.log", 100), ("traces/a-2.log", 50),
                          ("logs/m.log", 30), ("all.log", 7), ("all.log.1", 3),
                          ("audit.log", 5), ("config.json", 999)):
            path = os.path.join(d, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(b"x" * size)
        os.makedirs(os.path.join(d, "traces", "sub"))  # (a folder: not counted)
        u = storage.usage(d)
        assert u["traces"] == 150 and u["logs"] == 30 + 7 + 3 + 5, u
        assert u["total"] and u["floor"] == storage.floor(u["total"])
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("usage: traces, logs, all.log* and audit.log*; not config.json or folders  OK")


def test_read_only_lock_file():
    if not POSIX or ROOT:
        print("SKIP: a lock file this account may only read (POSIX permissions, not as root)")
        return
    d = tempfile.mkdtemp(prefix="s2n_lock_")
    path = os.path.join(d, datalock.LOCK_NAME)
    with open(path, "w", encoding="ascii") as fh:
        fh.write("424242\n")
    os.chmod(path, 0o400)
    try:
        assert datalock.acquire(d) is None, "a readable lock file was not used"
        assert datalock.holds(d)
        with open(path, encoding="ascii") as fh:
            assert fh.read() == "424242\n", "a read-only lock file was written"
        datalock.release(d)
        assert not datalock.holds(d) and datalock.holder(d) is None
    finally:
        datalock.release(d)
        os.chmod(path, 0o600)
        shutil.rmtree(d, ignore_errors=True)
    print("a read-only lock file: locked without writing the process id, released  OK")


def test_lock_file_that_takes_no_process_id():
    """A lock file the process id can't be written to (here /dev/full, Linux): the lock is
    held all the same; only the name in another start's refusal is lost."""
    if not os.path.exists("/dev/full") or not hasattr(os, "symlink"):
        print("SKIP: a lock file that takes no writes (/dev/full, Linux)")
        return
    d = tempfile.mkdtemp(prefix="s2n_lock_")
    try:
        os.symlink("/dev/full", os.path.join(d, datalock.LOCK_NAME))
        assert datalock.acquire(d) is None
        assert datalock.holds(d)
        datalock.release(d)
        assert not datalock.holds(d)
    finally:
        datalock.release(d)
        shutil.rmtree(d, ignore_errors=True)
    print("a lock file that takes no writes: locked all the same, released  OK")


def test_clock_without_boottime():
    """Where CLOCK_BOOTTIME can't be read (an older kernel), the elapsed time is
    time.monotonic()."""
    clock_gettime = getattr(storage.time, "clock_gettime", None)
    if clock_gettime is None or getattr(storage.time, "CLOCK_BOOTTIME", None) is None:
        print("SKIP: CLOCK_BOOTTIME (Linux)")
        return

    def refused(_clock):
        raise OSError(22, "Invalid argument")
    storage.time.clock_gettime = refused
    try:
        before = time.monotonic()
        elapsed = storage._elapsed()
        after = time.monotonic()
    finally:
        storage.time.clock_gettime = clock_gettime
    assert before <= elapsed <= after, (before, elapsed, after)
    print("no CLOCK_BOOTTIME: the monotonic clock is used  OK")


def main():
    test_history_space()
    test_unknown_disk()
    test_usage_counts_what_is_kept()
    test_read_only_lock_file()
    test_lock_file_that_takes_no_process_id()
    test_clock_without_boottime()
    print("\nPASS: disk space checks and the data directory lock at their edges")


if __name__ == "__main__":
    main()
