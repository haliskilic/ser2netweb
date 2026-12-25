"""Global logs must rotate, not grow forever (M8).

all.log was a plain FileHandler and audit.log a manual append — both grew
without bound (log maintenance only trimmed per-mapping logs). all.log now uses
a RotatingFileHandler and audit.log is size-rotated. This drives both past a
shrunk threshold and checks a backup appears.

Run: python3 tests/ops/test_log_rotation.py
"""
import logging
import os
import shutil
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import ser2netweb.state as st
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.state import AppState


def _close_loggers():
    for name in list(logging.root.manager.loggerDict):
        if name == "ser2net" or name.startswith("ser2net."):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)


def test_all_log_and_audit_rotate():
    d = tempfile.mkdtemp(prefix="s2n_rot_")
    # shrink thresholds BEFORE constructing AppState (read in _setup_logging)
    st.ALL_LOG_MAX_BYTES = 2048
    st.ALL_LOG_BACKUPS = 2
    st.AUDIT_LOG_MAX_BYTES = 512
    try:
        store = ConfigStore(os.path.join(d, "config.json"))
        state = AppState(store, AppConfig())

        for i in range(300):
            state.log(f"event {i} " + "x" * 40)
        assert os.path.exists(state.log_path + ".1"), "all.log did not rotate"

        for i in range(60):
            state.audit("10.0.0.1", "mapping_save", f"detail-{i}-" + "y" * 30)
        assert os.path.exists(os.path.join(state.data_dir, "audit.log.1")), "audit.log did not rotate"
        # the live audit.log stays small (rotation kicked in)
        assert os.path.getsize(os.path.join(state.data_dir, "audit.log")) <= st.AUDIT_LOG_MAX_BYTES + 512
        print("all.log + audit.log rotate past their size caps  OK")
    finally:
        _close_loggers()
        shutil.rmtree(d, ignore_errors=True)


def test_audit_log_held_open():
    """audit.log, then one of the older files, can't be renamed (Windows: another program has
    it open): the older files stay, and the next rotation that works shifts them."""
    d = tempfile.mkdtemp(prefix="s2n_rot_")
    path = os.path.join(d, "audit.log")
    held = [path]
    real = os.replace

    def replace(src, dst):
        if src in held:
            raise PermissionError(13, "The process cannot access the file")
        real(src, dst)

    def files() -> dict:
        out = {}
        for name in sorted(os.listdir(d)):
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                out[name] = fh.read().split("\n")[0].split("\t")[-1]
        return out

    def put(name: str, text: str) -> None:
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write(text + "\n")

    limit, st.AUDIT_LOG_MAX_BYTES = st.AUDIT_LOG_MAX_BYTES, 1
    try:
        put("audit.log", "live")
        older = {f"audit.log.{i}": f"old_{i}" for i in range(1, 6)}
        for name, text in older.items():
            put(name, text)
        with mock.patch.object(st.os, "replace", replace):
            for _i in range(7):
                st.write_audit_record(path, "ip", "x", max_age_s=86400)
            assert files() == {"audit.log": "live", **older}, files()
            # a backup held open: at most one place is lost, however often it is tried
            held[:] = [path + ".2"]
            for _i in range(7):
                st.write_audit_record(path, "ip", "x", max_age_s=86400)
            got = files()
            assert got == {"audit.log": "live", "audit.log.1": "old_1", "audit.log.2": "old_2",
                           "audit.log.4": "old_3", "audit.log.5": "old_4"}, got
            held.clear()
            st.write_audit_record(path, "ip", "x", user="new", max_age_s=86400)
            got = files()
            assert got == {"audit.log": "new", "audit.log.1": "live", "audit.log.2": "old_1",
                           "audit.log.3": "old_2", "audit.log.4": "old_3",
                           "audit.log.5": "old_4"}, got
        # ser2netweb ended halfway through a rotation: that part goes in at the next one
        put("audit.log.rotating", "halfway")
        st.write_audit_record(path, "ip", "x", max_age_s=86400)
        got = files()
        assert got["audit.log.1"] == "halfway" and got["audit.log"] == "new", got
        assert "audit.log.rotating" not in got, got
    finally:
        st.AUDIT_LOG_MAX_BYTES = limit
        shutil.rmtree(d, ignore_errors=True)
    print("audit.log or an older one held open: the older files are kept  OK")


def main():
    test_all_log_and_audit_rotate()
    test_audit_log_held_open()
    print("\nPASS: global log rotation (M8)")


if __name__ == "__main__":
    main()
