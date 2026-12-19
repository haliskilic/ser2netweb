"""Timed captures and TLS certificate notices when their files can't be written
(ser2netweb/capture.py, ser2netweb/certwatch.py), with a stand-in for the AppState.

  * a capture whose time is over while config.json can't be written: its trace is closed
    anyway, the log says it ends again at the next start, the audit log has the end;
  * a capture that is gone from the configuration is forgotten by the watcher; a watcher
    step that fails is logged and the watcher goes on;
  * cert-notices.json that is no object, or holds entries that make no sense: those are
    left out; the record of a certificate file that can't be read stays;
  * a notice record that can't be written is logged once (until a write works again).

Run: python3 tests/ops/test_capture_certs_edges.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import capture, certwatch
from ser2netweb.config import AppConfig, ConfigError, ConfigWriteError, MappingConfig

TMP = os.environ.get("TMPDIR") or None


class _State:
    """What Captures uses of an AppState: the configuration and its edit, the supervisor's
    retrace, the log and the audit log. ``write_fails``: the edit's save fails (kept in
    memory, ConfigWriteError raised), as with a full disk."""

    def __init__(self, mappings):
        self.config = AppConfig(mappings=mappings)
        self.lines: list[str] = []
        self.audits: list[tuple] = []
        self.retraced: list[str] = []
        self.write_fails = False
        self.supervisor = types.SimpleNamespace(retrace=self._retrace)

    async def _retrace(self, mapping_id):
        self.retraced.append(mapping_id)

    @contextlib.asynccontextmanager
    async def edit_config(self, keep_on_failure=False, backup=True):
        yield
        if self.write_fails:
            assert keep_on_failure, "a capture's end must stay in memory when it can't be saved"
            raise ConfigWriteError("config.json could not be written: No space left on device")

    def log(self, line):
        self.lines.append(line)

    def audit(self, *args):
        self.audits.append(args)


def _mapping(name, until=0.0):
    # fixed port: a configuration value only; no mapping is started here
    m = MappingConfig.from_dict({"name": name, "serial": {"port": f"/dev/{name}"},
                                 "network": {"port": 4000 + len(name)}})
    m.options.trace_until = until
    return m


async def test_capture_end_that_cannot_be_saved():
    over = _mapping("over", until=time.time() - 5)
    st = _State([over])
    st.write_fails = True
    caps = capture.Captures(st)
    assert caps.left(over) == 0.0
    await caps.check()
    assert over.options.trace_until == 0.0, "the end stays in memory"
    assert st.retraced == [over.id], "its trace is closed anyway"
    assert st.lines == [
        "[over] timed capture ended, but config.json could not keep that (config.json could "
        "not be written: No space left on device): it ends again at the next start",
        "[over] timed capture ended"], st.lines
    assert st.audits == [("local", "trace_capture_end", "over")], st.audits
    assert issubclass(ConfigWriteError, ConfigError)
    print("a capture's end that can't be saved: trace closed, said, audited  OK")


async def test_watcher_forgets_and_survives():
    running = _mapping("run", until=time.time() + 600)
    st = _State([running])
    caps = capture.Captures(st)
    left = caps.left(running)
    assert 590 < left <= 600, left
    assert running.id in caps._ends
    # the capture is gone from the configuration (its mapping deleted, a restore): forgotten
    st.config.mappings = []
    await caps.check()
    assert caps._ends == {}, caps._ends
    assert st.lines == [] and st.retraced == []

    # a step of the watcher that fails: logged, and the watcher keeps going
    calls = []

    async def failing_check():
        calls.append(time.monotonic())
        raise RuntimeError("mapping list changed during iteration")

    caps.check = failing_check
    old = capture.CHECK_S
    capture.CHECK_S = 0.02
    try:
        await caps.start()
        end = time.monotonic() + 5
        while len(calls) < 2 and time.monotonic() < end:
            await asyncio.sleep(0.01)
    finally:
        capture.CHECK_S = old
        await caps.stop()
    assert len(calls) >= 2, "the watcher stopped after its first error"
    assert st.lines[0] == ("timed captures: watcher error: mapping list changed during "
                           "iteration"), st.lines
    assert caps._task is None
    print("capture watcher: a capture gone from the configuration forgotten; an error "
          "logged, the watcher goes on  OK")


def test_notice_file_contents():
    d = tempfile.mkdtemp(prefix="s2n_cert_", dir=TMP)
    try:
        path = os.path.join(d, certwatch.NOTICES_FILE)
        for text in ("[1, 2]", '"text"', "null", "{broken", ""):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            assert certwatch.load_notices(path) == {}, text
        good = {"m1|a.pem": [1700000000, 30], "admin|b.pem": [1700000000, 7, ["e-mail"]]}
        bad = {"x|1": [1, 2, 3], "x|2": "no", "x|3": [True, 3], "x|4": [1, 2, [5]],
               "x|5": [1], "x|6": [1, 2, "webhook"]}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(dict(good, **bad), fh)
        assert certwatch.load_notices(path) == good
        assert certwatch.load_notices(os.path.join(d, "missing.json")) == {}

        # kept while unused: the record of a file that can't be read stays (only one
        # proven renewed is forgotten), a deleted mapping's goes
        config = types.SimpleNamespace(get_mapping=lambda key: object() if key == "m1" else None)
        notices = {"m1|" + os.path.join(d, "gone.pem"): [1700000000, 30],
                   "admin|" + os.path.join(d, "gone2.pem"): [1700000000, 7],
                   "m9|" + os.path.join(d, "gone3.pem"): [1700000000, 30]}
        kept = certwatch.kept_unused(notices, set(), config)
        assert set(kept) == {"m1|" + os.path.join(d, "gone.pem"),
                             "admin|" + os.path.join(d, "gone2.pem")}, kept
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("cert-notices.json: no object / broken -> {}; senseless entries left out; an "
          "unreadable file's record stays, a deleted mapping's goes  OK")


async def test_notice_write_failure_logged_once():
    d = tempfile.mkdtemp(prefix="s2n_cert_", dir=TMP)
    try:
        blocker = os.path.join(d, "data")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("a file where the data directory should be")
        lines: list[str] = []
        st = types.SimpleNamespace(data_dir=blocker, log=lines.append, config=AppConfig())
        watch = certwatch.CertWatch(st)
        sent = watch._remember("m1|a.pem", [1700000000, 30])
        await sent(["webhook"], [])
        await sent(["webhook", "e-mail"], ["e-mail"])
        assert len(lines) == 1, lines
        assert lines[0].startswith(f"TLS certificate notices: {certwatch.NOTICES_FILE} could "
                                   "not be written ("), lines
        assert lines[0].endswith("): a notification may be sent again after a restart"), lines
        # nobody got it: nothing written (the next check tries again)
        await sent(["webhook"], ["webhook"])
        assert len(lines) == 1
        # it can be written again: kept, with the channel that missed it
        os.remove(blocker)
        os.makedirs(blocker)
        await sent(["webhook", "e-mail"], ["e-mail"])
        assert certwatch.load_notices(watch.notices_path) == {
            "m1|a.pem": [1700000000, 30, ["e-mail"]]}
        assert watch._save_failed is False and len(lines) == 1
        # failing again after a write that worked: said again
        shutil.rmtree(blocker)
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("x")
        await sent(["webhook"], [])
        assert len(lines) == 2, lines
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a notice record that can't be written: logged once until a write works  OK")


def main():
    asyncio.run(test_capture_end_that_cannot_be_saved())
    asyncio.run(test_watcher_forgets_and_survives())
    test_notice_file_contents()
    asyncio.run(test_notice_write_failure_logged_once())
    print("\nPASS: capture and certificate notice edges")


if __name__ == "__main__":
    main()
