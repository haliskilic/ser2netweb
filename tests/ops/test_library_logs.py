"""Other libraries' log records and the console queue (ser2netweb/logsetup.py): limits and
records that can't be written.

  * the ser2netweb log's own records are not taken a second time from the root logger;
  * a library message longer than LIBRARY_LINE_MAX is cut, with how much was left out;
  * past LIBRARY_KEYS_MAX different messages, the others share one repeat limit;
  * a library record whose message can't be made (wrong format arguments) is lost
    quietly: no exception, nothing written to stderr;
  * the console queue counts a record it can't prepare as dropped and says so with the
    next line; closing it while the queue is full and the console stuck returns.

Run: python3 tests/ops/test_library_logs.py
"""
from __future__ import annotations

import contextlib
import io
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import logsetup


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _logger(name):
    lg = logging.getLogger(name)
    lg.handlers.clear()
    lg.propagate = False
    lg.setLevel(logging.INFO)
    out = Collect()
    lg.addHandler(out)
    return lg, out


def _record(name, msg, *args, level=logging.WARNING):
    return logging.LogRecord(name, level, __file__, 1, msg, args or None, None)


def test_library_limits():
    lg, out = _logger("t.libs.limits")
    h = logsetup.LibraryLogHandler(lg)
    # ser2netweb's own records (a test's logger that propagates) are not taken again
    for name in ("ser2net", "ser2net.web"):
        assert h.handle(_record(name, "own line")) is False
    assert out.lines == []

    # a long message is cut, saying how much was left out
    long = "x" * (logsetup.LIBRARY_LINE_MAX + 345)
    h.handle(_record("uvicorn.error", long, level=logging.ERROR))
    assert out.lines == [f"ERROR: uvicorn.error: {'x' * logsetup.LIBRARY_LINE_MAX}… "
                         "(345 more characters)"], out.lines[0][-60:]
    out.lines.clear()

    # LIBRARY_KEYS_MAX different messages each get a limit of their own; the ones after
    # share one: the first of them is written, the others held back
    for i in range(logsetup.LIBRARY_KEYS_MAX - 1):
        h.handle(_record("scanner", f"probe {i} from 192.0.2.{i}"))
    assert len(out.lines) == logsetup.LIBRARY_KEYS_MAX - 1, len(out.lines)
    for i in range(5):
        h.handle(_record("scanner", f"late probe {i}"))
    assert out.lines[-1] == "WARNING: scanner: late probe 0", out.lines[-2:]
    assert len(out.lines) == logsetup.LIBRARY_KEYS_MAX, len(out.lines)
    # the same message again within the limit: held back too
    h.handle(_record("scanner", "probe 0 from 192.0.2.0"))
    assert len(out.lines) == logsetup.LIBRARY_KEYS_MAX
    # INFO from a library (a handler at a lower level): no level prefix
    h2 = logsetup.LibraryLogHandler(lg)
    h2.setLevel(logging.INFO)
    h2.handle(_record("lib.info", "plain %s", "news", level=logging.INFO))
    assert out.lines[-1] == "lib.info: plain news", out.lines[-1]
    print("library records: own not twice, long cut, 64 keys then one shared limit  OK")


def test_old_messages_make_room():
    """The keys whose time is over don't take part in the 64 any more."""
    class Later:
        now = 1000.0

        def monotonic(self):
            return self.now

    lg, out = _logger("t.libs.old")
    h = logsetup.LibraryLogHandler(lg)
    real, clock = logsetup.time, Later()
    logsetup.time = clock
    try:
        for i in range(logsetup.LIBRARY_KEYS_MAX + 6):
            h.handle(_record("can", f"Invalid Frame: {i}"))
            h.handle(_record("can", f"Invalid Frame: {i}"))
        clock.now += logsetup.LIBRARY_REPEAT_S + 1
        out.lines.clear()
        for i in range(4):
            h.handle(_record("uvicorn.error", f"new problem {i}", level=logging.ERROR))
        assert out.lines == [f"ERROR: uvicorn.error: new problem {i}" for i in range(4)], out.lines
        assert len(h._next) == 4 and set(h._held) <= set(h._next), (len(h._next), h._held)
    finally:
        logsetup.time = real
    print("library records: messages whose minute is over make room for new ones  OK")


def test_unwritable_library_record_is_lost_quietly():
    lg, out = _logger("t.libs.bad")
    h = logsetup.LibraryLogHandler(lg)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        h.handle(_record("lib.bad", "%d connections", "many"))  # %d of a text
        h.handle(_record("lib.bad", "only %s and %s", "one"))
    assert out.lines == [] and err.getvalue() == "", (out.lines, err.getvalue())
    # the handler still works for the next one
    h.handle(_record("lib.bad", "%d sessions", 3))
    assert out.lines == ["WARNING: lib.bad: 3 sessions"], out.lines
    print("a library record that can't be formatted: lost quietly, the next one written  OK")


class Gate(io.StringIO):
    def __init__(self):
        super().__init__()
        self.open = threading.Event()
        self.open.set()

    def write(self, text):
        self.open.wait()
        return super().write(text)


def test_console_queue_counts_unpreparable_records():
    console = Gate()
    target = logging.StreamHandler(console)
    target.setFormatter(logging.Formatter("%(message)s"))
    h = logsetup.ConsoleQueueHandler(target)
    lg = logging.getLogger("t.libs.console")
    lg.handlers.clear()
    lg.propagate = False
    lg.setLevel(logging.INFO)
    lg.addHandler(h)
    try:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            lg.info("%d lines", "some")  # can't be prepared
        assert err.getvalue() == "", err.getvalue()
        assert h.dropped == 1
        lg.info("next")
        lines = console.getvalue().splitlines()
        assert lines == ["... 1 console line(s) dropped: the console did not take them "
                         "(all.log has them)", "next"], lines
        assert h.take_dropped() == 0
    finally:
        h.close()
    print("console: a record that can't be prepared is counted, said with the next line  OK")


def test_close_with_a_full_queue_and_a_stuck_console():
    console = Gate()
    target = logging.StreamHandler(console)
    h = logsetup.ConsoleQueueHandler(target, maxsize=2, wait=0.01)
    lg = logging.getLogger("t.libs.full")
    lg.handlers.clear()
    lg.propagate = False
    lg.setLevel(logging.INFO)
    lg.addHandler(h)
    console.open.clear()  # the console takes nothing
    for i in range(6):
        lg.info("line %d", i)
    assert h.items.full() and h.dropped >= 3, (h.items.qsize(), h.dropped)
    thread = h.console._thread
    t0 = time.monotonic()
    h.console.stop(timeout=0.2)
    took = time.monotonic() - t0
    assert took < 2, took
    assert h.console._thread is None and thread.is_alive()  # left to the stuck console
    console.open.set()  # it takes output again: the thread writes what is queued
    end = time.monotonic() + 5
    while time.monotonic() < end and "line" not in console.getvalue():
        time.sleep(0.01)
    assert "line 0" in console.getvalue(), console.getvalue()
    h.items.put(None)  # end the thread now
    thread.join(5)
    assert not thread.is_alive()
    h.console.stop()  # stopped already: nothing to do
    print("close with a full queue and a stuck console: returns, the thread is left  OK")


def main():
    test_library_limits()
    test_old_messages_make_room()
    test_unwritable_library_record_is_lost_quietly()
    test_console_queue_counts_unpreparable_records()
    test_close_with_a_full_queue_and_a_stuck_console()
    print("\nPASS: library records and console queue limits")


if __name__ == "__main__":
    main()
