"""The edges of the traffic history's manager (ser2netweb/history/manager.py), its CPU budget
(ser2netweb/history/budget.py) and its command line (ser2netweb/history/cli.py), called
directly on an AppState (no server).

Checked:
  * the Line handle forwards CAN frames, results, batches and settings to the line's store
    (the offers say yes without one);
  * a history folder that can't be made (the store says why it does not write), a manifest
    that can't be marked deleted at start (the next start marks it), a store that can't be
    opened: logged, start goes on;
  * the follower: the configuration changed directly (a new default size, a line off) is
    applied at its next look, the hourly chain heads are written by it, and a look that
    fails is logged and the next one goes on; sync() of a manager not started opens nothing;
  * chain heads: a store that gives none is logged and the others are written; anchors.log
    that can't be written: write_anchors() writes none, a delete deletes nothing (the
    line's head stays), close() logs it and still closes;
  * a store being opened as the manager closes is closed in a thread of its own (one that
    fails to open leaves nothing behind);
  * what is no line key is refused (reader, delete); a reader of a line without a store has
    no live index; lines() of a folder that can't be read; totals() without the disk's
    figures; archive() of a line that records and of one that is gone; a setting set to what
    it is changes nothing; a change to the section while the engine is stopped is audited
    and opens nothing; an on_clear callback or a capture point's settle that fails is
    logged and the action goes on; a folder already gone is removed without an error;
  * the budget: the places on a free-threaded Python, follow() outside an event loop, an
    urgent waiter that gives up, a waiter cancelled just as it was handed a place keeps it,
    an urgent function that fails, suspend() without a place, a still holder that ticks
    while its lent place is taken waits for a place again (or gives up, cancelled);
  * the command line: verify against a chain head whose segment was dropped since, a tail
    being written (a note), export to the standard output with a CAN id and mask, line
    folders of a folder that is one or is gone, python -m ser2netweb.history.cli; paths that
    can't be read or hold no history (exit status 2); export -o: a file that was there stays.

Run: python3 tests/history/test_history_manager_edges.py
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from tests import _history_data as data
from tests._server import free_port

from ser2netweb.can.frame import Frame
from ser2netweb.config import AppConfig, ConfigError, ConfigStore
from ser2netweb.history import budget as B
from ser2netweb.history import cli as history_cli
from ser2netweb.history import manager as manager_module
from ser2netweb.history import records as R
from ser2netweb.history.manager import HistoryManager, Line, bus_key, mapping_key
from ser2netweb.history.reader import HistoryReader, anchor_text, verify_path
from ser2netweb.history.segment import ZERO_CHAIN, list_segments, read_manifest, write_manifest
from ser2netweb.history.store import HistoryStore
from ser2netweb.state import AppState

A, Bm = "a00000000001", "a00000000002"
MB = 1024 * 1024


def mapping(mid: str, name: str) -> dict:
    # (disabled: nothing listens on the port)
    return {"id": mid, "name": name, "enabled": False,
            "serial": {"port": f"/dev/s2n-hist-{mid}"}, "network": {"port": free_port()}}


def _close_loggers() -> None:
    for name in list(logging.root.manager.loggerDict):
        if name == "ser2net" or name.startswith("ser2net."):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)


def wait_for(pred, timeout: float = 10.0, what: str = "") -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"timed out: {what}")
        time.sleep(0.01)


async def await_for(pred, timeout: float = 10.0, what: str = "") -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"timed out: {what}")
        await asyncio.sleep(0.01)


class Env:
    def __init__(self, config: dict, prepare=None) -> None:
        self.dir = tempfile.mkdtemp(prefix="s2n_hist_mge_")
        if prepare is not None:
            prepare(self.dir)
        self.store = ConfigStore(os.path.join(self.dir, "config.json"))
        cfg = AppConfig.from_dict(config)
        self.store.save(cfg)
        self.state = AppState(self.store, cfg)
        self.logs: list[str] = []
        real_log = self.state.log

        def log(msg: str) -> None:
            self.logs.append(msg)
            real_log(msg)
        self.state.log = log
        self.h: HistoryManager = self.state.history
        self.loop = asyncio.new_event_loop()

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def logged(self, text: str) -> bool:
        return any(text in m for m in self.logs)

    def audit(self) -> list:
        return [r for r in self.state.read_audit() if r["action"].startswith("history")
                and r["action"] != "history_anchors"]

    def folder(self, key: str) -> str:
        return os.path.join(self.h.folder, key)

    def close(self) -> None:
        self.run(self.h.close())
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.dir, ignore_errors=True)


def manifest(folder: str) -> dict:
    """manifest.json of a line folder (Windows: tried again while it is being replaced)."""
    end = time.monotonic() + 10
    while True:
        man = read_manifest(folder)
        if man is not None or time.monotonic() > end:
            assert man is not None, folder
            return man
        time.sleep(0.01)


def read_events(folder: str, **kw) -> list:
    with HistoryReader(folder) as r:
        return list(r.iter_events(types=list(R.NAMES.values()), **kw))


class _Tx:
    def __init__(self, ts: int, can_id: int, data_: bytes, flags: int = 0) -> None:
        self.ts, self.can_id, self.data, self.flags = ts, can_id, data_, flags


# ---------------------------------------------------------------------------- the manager
def test_line_forwards_can_and_batches():
    d = tempfile.mkdtemp(prefix="s2n_hist_mge_")
    key = bus_key("b00000000001")
    st = HistoryStore(os.path.join(d, key), key, limit=4 * MB, kind="can",
                      settings={"bus": {"bitrate": 500000}})
    try:
        line = Line(key)
        now = time.time_ns()
        f = Frame(1, now, 0, 0x123, 0, 2, b"\x01\x02", 0)
        # no store: nothing is recorded, the offers say yes (nothing for the caller to keep)
        assert line.offer_can_rx([f]) and line.offer_can([f]) and line.offer_can_tx(1, f, "ok")
        assert line.offer_can_tx_many([(1, f, "ok")])
        line.can_tx(1, f, "ok")
        line.data_batch([(R.FROM_DEVICE, now, 0, b"nobody", None)])
        line.set_settings({"bus": {"bitrate": 1}})
        line.store = st
        sid = line.open_session("native", "10.0.0.8:4000", "veli", "operator")
        assert line.offer_can_rx([f]) is True
        line.can_tx(sid, _Tx(now + 1000, 0x7E0, b"\x02\x10\x03"), "ok")
        assert line.offer_can_tx(sid, _Tx(now + 2000, 0x7E1, b"\x03"), "refused") is True
        assert line.offer_can_tx_many([(sid, _Tx(now + 3000, 0x7E2, b"\x04"), "expired")])
        line.data_batch([(R.FROM_DEVICE, now + 4000, 0, b"batched", None),
                         (R.TO_DEVICE, now + 5000, sid, b"sent", None)])
        st.flush().result(60)
        evs = read_events(st.folder)
        got = [(e.name, e.data) for e in evs if e.is_data]
        assert got == [("can_rx", b"\x01\x02"), ("can_tx", b"\x02\x10\x03"),
                       ("can_tx", b"\x03"), ("can_tx", b"\x04"),
                       ("from_device", b"batched"), ("to_device", b"sent")], got
        results = [e.to_dict().get("result") for e in evs if e.type == R.CAN_TX]
        assert results == ["ok", "refused", "expired"], [e.to_dict() for e in evs
                                                         if e.type == R.CAN_TX]
        # the settings go to the next SNAPSHOT (a new segment: after a clear)
        line.set_settings({"bus": {"bitrate": 250000}})
        st.clear("admin").result(60)
        snaps = [e.attrs["settings"] for e in read_events(st.folder) if e.type == R.SNAPSHOT]
        assert snaps == [{"bus": {"bitrate": 250000}}], snaps
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("Line: CAN frames, results, batches and settings go to the store; the offers say yes "
          "without one  OK")


def test_start_on_a_folder_that_cant_be_used():
    def history_is_a_file(d: str) -> None:
        with open(os.path.join(d, "history"), "wb") as fh:
            fh.write(b"not a folder")

    env = Env({"mappings": [mapping(A, "PLC-1")]}, prepare=history_is_a_file)
    h, key = env.h, mapping_key(A)
    try:
        env.run(h.start())
        # (the store opens and says why it does not write: the line's folder can't be made)
        st = h.store(key)
        assert st is not None
        wait_for(lambda: st.usage()["paused"] == "write-error", what="paused")
        assert env.logged(f"history {key}: not written"), env.logs
        listed = env.run(h.lines())
        assert [(i["key"], i["recording"], i["paused"]) for i in listed] == [
            (key, True, "write-error")], listed
        assert listed[0]["error"], listed   # (the OS's text: it differs on Windows)
    finally:
        env.close()
    # a gone line's manifest that can't be marked deleted at start: the next start does
    env = Env({"mappings": [mapping(A, "PLC-1")]})
    h = env.h
    gone = mapping_key("a00000000099")
    folder = env.folder(gone)
    old = HistoryStore(folder, gone, limit=MB, label="Old")
    old.from_device(b"recorded before the line was deleted")
    old.close()
    real = manager_module.write_manifest
    tried: list = []

    def no_room(f, doc):
        tried.append(f)
        raise OSError(28, "No space left on device")

    manager_module.write_manifest = no_room
    try:
        env.run(h.start())
        assert tried == [folder] and manifest(folder)["deleted"] is False
        assert h.store(mapping_key(A)) is not None
    finally:
        manager_module.write_manifest = real
    try:
        env.run(h.close())
        env.run(h.start())
        assert manifest(folder)["deleted"] is True
    finally:
        env.close()
    print("start: a history folder that can't be made (paused: write-error), a manifest not "
          "marked deleted is marked at the next start  OK")


def test_follower_and_direct_config_edits():
    env = Env({"mappings": [mapping(A, "PLC-1"), mapping(Bm, "Scale")]})
    h, a, b = env.h, mapping_key(A), mapping_key(Bm)
    real_sync_s = manager_module.SYNC_S
    try:
        env.run(h.sync())   # (not started: opens nothing)
        assert h._stores == {}
        manager_module.SYNC_S = 0.02
        env.run(h.start())
        st = h.store(a)
        h.line(a).from_device(b"some traffic")
        h.line(b).from_device(b"b's traffic")
        h.store(b).flush().result(60)
        settled: list = []

        def settle_fails():
            settled.append(1)
            raise RuntimeError("the capture point is gone")
        h.line(a).settle = settle_fails

        async def follow():
            # the default size changed in the live configuration directly: applied
            env.state.config.history.default_mb = 7
            await await_for(lambda: st.limit == 7 * MB, what="the new limit")
            assert settled and env.logged(f"history {a}: what was collected can't be "
                                          "handed over"), env.logs
            # a line turned off in it directly: its store closes, the folder stays (not deleted)
            env.state.config.history.lines[b] = {"off": True}
            await await_for(lambda: h.store(b) is None, what="b closed")
            assert manifest(env.folder(b))["deleted"] is False
            # the hourly chain heads: written by the follower
            h._anchor_due = 0.0
            await await_for(lambda: h.anchor(a) is not None, what="a's chain head")
            # a look that fails is logged; the next one goes on
            real = h.sync
            calls = [0]

            async def failing_once():
                calls[0] += 1
                if calls[0] == 1:
                    raise RuntimeError("config being replaced")
                await real()
            h.sync = failing_once
            await await_for(lambda: env.logged("following the configuration failed: config "
                                               "being replaced"), what="the failure logged")
            env.state.config.history.lines.pop(b)
            await await_for(lambda: h.store(b) is not None, what="b open again")
            assert calls[0] >= 2

        env.run(follow())
    finally:
        manager_module.SYNC_S = real_sync_s
        env.close()
    print("the follower: a new default and a line off applied, the hourly heads written, a "
          "failed look logged and the next goes on; sync() before start opens nothing  OK")


def test_chain_heads_that_cant_be_written():
    env = Env({"mappings": [mapping(A, "PLC-1"), mapping(Bm, "Scale")]})
    h, a, b = env.h, mapping_key(A), mapping_key(Bm)
    try:
        env.run(h.start())
        h.line(a).from_device(b"a's traffic")
        h.line(b).from_device(b"b's traffic")
        # a store that gives no chain head: logged, the others are written
        failed = concurrent.futures.Future()
        failed.set_exception(OSError(5, "I/O error"))
        st_a = h.store(a)
        st_a.chain_head = lambda: failed
        assert env.run(h.write_anchors()) == 1
        assert h.anchor(a) is None and h.anchor(b) is not None
        assert env.logged(f"history {a}: no chain head written"), env.logs
        del st_a.chain_head
        # anchors.log can't be written (here: a folder in its place)
        path = os.path.join(h.folder, "anchors.log")
        os.remove(path)
        os.makedirs(path)
        h.line(b).from_device(b"more")
        assert env.run(h.write_anchors()) == 0
        assert env.logged("the chain heads were not written to anchors.log"), env.logs
        moved = h.anchor(b)
        # ... a delete then deletes nothing and keeps the line's chain head
        env.run(h.set_line(b, {"off": True}, user="admin"))
        try:
            env.run(h.delete(b, user="admin"))
        except OSError:
            pass
        else:
            raise AssertionError("deleted without its reset")
        assert os.path.isdir(env.folder(b)) and h.anchor(b) == moved
        assert h._written.get(b) is not None
        # ... and close() logs it and still closes
        env.run(h.close())
        assert env.logged("the last chain heads were not written"), env.logs
        try:
            HistoryStore(env.folder(a), a, limit=MB, pool=h.pool)
        except RuntimeError:
            pass
        else:
            raise AssertionError("the pool was not closed")
    finally:
        env.close()
    print("chain heads: a store without one is logged, anchors.log that can't be written "
          "writes none, deletes nothing (the head stays), close() still closes  OK")


def test_store_opening_as_the_manager_closes():
    key = mapping_key(A)
    env = Env({"mappings": [mapping(A, "PLC-1")], "history": {"lines": {key: {"off": True}}}})
    h = env.h
    real_store, real_sync_s = manager_module.HistoryStore, manager_module.SYNC_S
    entered, gate, ended = threading.Event(), threading.Event(), threading.Event()
    made: list = []
    fail = [False]

    def slow_store(folder, k, **kw):
        entered.set()
        try:
            gate.wait(10)
            if fail[0]:
                raise OSError(5, "the disk went away")
            kw["pool"] = None   # (the manager's pool is closed by then)
            st = real_store(folder, k, **kw)
            made.append(st)
            return st
        finally:
            ended.set()

    async def round_trip():
        entered.clear()
        gate.clear()
        ended.clear()
        await h.start()
        env.state.config.history.lines.pop(key)   # (on: the follower opens it)
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
        assert entered.is_set()
        await h.close()
        assert h.store(key) is None
        gate.set()

    def no_store(folder, k, **kw):
        raise OSError(13, "Permission denied")

    errors: list = []
    env.loop.set_exception_handler(lambda _l, ctx: errors.append(ctx))
    manager_module.SYNC_S = 0.02
    try:
        # a store that can't be opened: logged, the line records nothing, start goes on
        manager_module.HistoryStore = no_store
        env.state.config.history.lines.pop(key)
        env.run(h.start())
        assert h.store(key) is None and not h.line(key).recording
        assert env.logged(f"history {key}: can't be opened: [Errno 13] Permission denied"), \
            env.logs
        env.run(h.close())
        env.state.config.history.lines[key] = {"off": True}
        manager_module.HistoryStore = slow_store
        env.run(round_trip())
        env.run(await_for(lambda: made and made[0]._finished.is_set(), what="orphan closed"))
        assert h.store(key) is None and not h.line(key).recording
        v = verify_path(env.folder(key))
        assert v["ok"] and not v["open"], v   # (closed with its footer)
        # one that fails to open as the manager closes leaves nothing behind
        fail[0] = True
        env.state.config.history.lines[key] = {"off": True}
        env.run(round_trip())

        async def callbacks_run():
            await await_for(ended.is_set, what="the open ended")
            for _ in range(10):   # (the thread's result, then the done callbacks)
                await asyncio.sleep(0)
        env.run(callbacks_run())
        # (asyncio of Python 3.12 and later reports the failure of a shielded future whose
        # waiter was cancelled itself: "OSError exception in shielded future")
        other = [e for e in errors if "exception in shielded future" not in e.get("message", "")]
        assert len(made) == 1 and other == [], errors
    finally:
        manager_module.HistoryStore = real_store
        manager_module.SYNC_S = real_sync_s
        gate.set()
        env.close()
    print("a store that can't be opened is logged; one being opened as the manager closes is "
          "closed in a thread of its own; one that fails then leaves nothing  OK")


class _NoUsage:
    def __init__(self, *_a, **_kw) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def usage(self):
        raise OSError(13, "Permission denied")


def test_reading_and_settings_edges():
    env = Env({"mappings": [mapping(A, "PLC-1")]})
    h, a = env.h, mapping_key(A)
    gone = mapping_key("a00000000077")
    try:
        for bad in ("x-1", "", "m-"):
            for call in (lambda k: h.reader(k), lambda k: env.run(h.delete(k))):
                try:
                    call(bad)
                except ConfigError as e:
                    assert "traffic history key" in str(e), e
                else:
                    raise AssertionError(f"{bad!r} taken")
        env.run(h.start())
        h.line(a).from_device(b"0123456789" * 50)
        h.store(a).flush().result(60)
        # the folder of a line that is gone
        old = HistoryStore(env.folder(gone), gone, limit=MB, label="Old line")
        old.from_device(b"recorded before the line was deleted")
        old.set_deleted(True)
        old.close()
        assert h.reader(gone).live_index(1) is None   # (no store: no live index)
        # lines(): a folder whose usage can't be read is listed with nothing used
        real_reader = manager_module.HistoryReader
        manager_module.HistoryReader = _NoUsage
        try:
            listed = {i["key"]: i for i in env.run(h.lines())}
        finally:
            manager_module.HistoryReader = real_reader
        assert listed[gone]["used"] == 0 and listed[gone]["deleted"] \
            and listed[gone]["label"] == "Old line", listed[gone]
        assert listed[a]["used"] > 0 and listed[a]["recording"]
        # totals() without the disk's figures
        real_space = manager_module.storage.space
        manager_module.storage.space = lambda _d: None
        try:
            t = env.run(h.totals())
        finally:
            manager_module.storage.space = real_space
        assert t["free"] is None and t["total"] is None and t["fits"] and t["short"] == 0, t
        assert t["used"] >= listed[a]["used"] and t["planned"] >= 100 * MB, t
        # archive(): a line that records (its chain head in the manifest) and a gone one
        for key, has_head in ((a, True), (gone, False)):
            out = os.path.join(env.dir, f"{key}.zip")
            got = env.run(h.archive(key, out))
            assert got["segments"] >= 1 and (got["head"] is not None) == has_head, got
            assert verify_path(out)["ok"], verify_path(out)
            with zipfile.ZipFile(out) as zf:
                man = json.loads(zf.read("manifest.json"))
            assert man["archive"]["head"] == got["head"], man["archive"]
        # a setting set to what it is: nothing written, no audit record
        before = len(env.audit())
        env.run(h.set_default(100, user="admin"))
        env.run(h.set_line(a, {}, user="admin"))
        assert len(env.audit()) == before, env.audit()
        # an on_clear callback that fails: logged, the clear goes on
        h.on_clear.append(lambda k, why: (_ for _ in ()).throw(ValueError("replay index")))
        assert env.run(h.delete(a, user="admin")) == "cleared"
        assert env.logged(f"history {a}: an on_clear callback failed"), env.logs
        assert env.audit()[0]["action"] == "history_clear", env.audit()[0]
        # the section changed while the engine is stopped: audited, nothing opened
        env.run(h.close())

        async def restore():
            async with h.changing(user="admin", why="backup B1"):
                async with env.state.edit_config():
                    env.state.config.history.default_mb = 50
                    env.state.config.history.lines[a] = {"off": True}
        env.run(restore())
        details = [r["detail"] for r in env.audit()[:2]]
        assert any("100 MB -> 50 MB (backup B1)" in x for x in details) and \
            any(f"{a}: default -> off (backup B1)" in x for x in details), details
        assert h._stores == {}
    finally:
        env.close()
    print("reading and settings: what is no line key refused, no live index without a "
          "store, lines() and totals() with what can't be read, archive(), no-op settings, "
          "a failing on_clear, a change while stopped  OK")


def test_dormant_folders_and_removal():
    d = tempfile.mkdtemp(prefix="s2n_hist_mge_")
    try:
        # a stand-in state without a saved default: only the live lines keep a segment
        state = types.SimpleNamespace(data_dir=d, log=lambda _m: None)
        h = HistoryManager(state)
        for key in (mapping_key(A), bus_key("b00000000001")):
            os.makedirs(os.path.join(h.folder, key))
        os.makedirs(os.path.join(h.folder, "not-a-line"))
        h._present_keys = frozenset([mapping_key(A)])
        got = sorted((os.path.basename(f), live) for f, live in h._dormant())
        assert got == [(bus_key("b00000000001"), False), (mapping_key(A), True)], got
        h.pool.close()
        # a folder already gone: nothing to do, no error
        manager_module._remove_tree(os.path.join(d, "never-there"))
        if os.name != "posix" or os.geteuid() == 0:
            print("SKIP: a folder that can't be deleted (POSIX permissions, not root)")
        else:
            parent = os.path.join(d, "locked")
            os.makedirs(os.path.join(parent, "line"))
            with open(os.path.join(parent, "line", "seg"), "wb") as fh:
                fh.write(b"x")
            os.chmod(parent, 0o500)
            try:
                t0 = time.monotonic()
                try:
                    manager_module._remove_tree(os.path.join(parent, "line"))
                except PermissionError:
                    pass
                else:
                    raise AssertionError("removed from a read-only folder")
                assert time.monotonic() - t0 < manager_module.REMOVE_RETRY_S   # (no retry)
                assert os.path.isdir(os.path.join(parent, "line"))
            finally:
                os.chmod(parent, 0o700)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the folders kept for room-making without a saved default; a folder gone is no "
          "error, one that can't be deleted raises at once (not Windows)  OK")


# ---------------------------------------------------------------------------- the budget
def test_budget_edges():
    # the places on a free-threaded Python: half the CPUs, 2 to 4
    had = hasattr(sys, "_is_gil_enabled")
    real_gil = getattr(sys, "_is_gil_enabled", None)
    sys._is_gil_enabled = lambda: False
    try:
        n = B.default_slots()
        assert n == max(2, min(4, (os.cpu_count() or 2) // 2)) and 2 <= n <= 4, n
        assert B.Budget().slots == n
        sys._is_gil_enabled = lambda: True
        assert B.default_slots() == 1
    finally:
        if had:
            sys._is_gil_enabled = real_gil
        else:
            del sys._is_gil_enabled
    b = B.Budget(slots=1)
    b.follow()   # (no event loop running: nothing to follow)
    assert b._loop is None and not b._beating
    assert B.call("export", lambda x, y: x + y, 2, 3) == 5   # (the module's budget)
    with b.suspend():   # (holds no place: nothing to give up)
        assert not b.holds()
    real = (B.CANCEL_LOOK_S, B.STALL_S, B.URGENT_LOOK_S)
    B.CANCEL_LOOK_S = 0.02
    try:
        _budget_cancelled_waiters()
        _budget_still_holder(cancelled=False)
        _budget_still_holder(cancelled=True)
        _budget_urgent_function_fails()
    finally:
        B.CANCEL_LOOK_S, B.STALL_S, B.URGENT_LOOK_S = real
    print("budget: free-threaded places, follow() without a loop, cancelled waiters (urgent, "
          "and one handed its place), a failing urgent function, a still holder that waits "
          "for a place again  OK")


def _holder(b: B.Budget, kind: str = "replay"):
    """A thread holding a place until `leave` is set."""
    inside, leave, done = threading.Event(), threading.Event(), threading.Event()

    def run():
        with b.slot(kind):
            inside.set()
            leave.wait(10)
        done.set()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert inside.wait(5)
    return leave, done, t


def _budget_cancelled_waiters():
    B.STALL_S = 30.0   # (the holder, which does not tick, is not lent out meanwhile)
    b = B.Budget(slots=1)
    leave, done, t = _holder(b)
    # an urgent waiter that gives up: out of the urgent queue, its block runs without a place
    cancel = threading.Event()
    ran: list = []

    def urgent_waiter():
        with b.slot("archive", cancel=cancel, urgent=True):
            ran.append(b.holds())
    w = threading.Thread(target=urgent_waiter)
    w.start()
    wait_for(lambda: b.waiting() == 1, what="the urgent waiter queued")
    cancel.set()
    w.join(5)
    assert ran == [False] and not b._urgent and b.waiting() == 0, (ran, b._urgent)
    # a waiter whose cancel comes just as it is handed the place keeps it
    class LateCancel:
        looks = 0

        def is_set(self) -> bool:
            self.looks += 1
            if self.looks == 1:
                return False
            leave.set()   # (the holder leaves: its place goes to this waiter now)
            assert done.wait(5)
            return True

    flag = LateCancel()
    with b.slot("export", cancel=flag):
        assert b.holds() and flag.looks == 2
        assert b._free == 0
    t.join(5)
    assert b._free == 1 and not b._holders and b.waiting() == 0, (b._free, b._holders)


def _budget_still_holder(cancelled: bool):
    """A holder still for STALL_S lends its place; when it ticks while the place is taken, it
    waits for a place again (or, cancelled, goes on without one)."""
    B.STALL_S = 0.05   # (the still holder's place is lent soon)
    b = B.Budget(slots=1)
    go, ticked = threading.Event(), threading.Event()
    cancel = threading.Event()
    seen: list = []

    def still():
        with b.slot("replay", cancel=cancel):
            assert go.wait(10)
            b.tick()
            seen.append(b.holds())
            ticked.set()
    a = threading.Thread(target=still)
    a.start()
    wait_for(lambda: b._holders, what="the holder")
    inside, leave = threading.Event(), threading.Event()

    def other():
        with b.slot("export"):
            inside.set()
            leave.wait(10)
    o = threading.Thread(target=other)
    o.start()
    assert inside.wait(5)   # (the still holder's place was lent to it)
    assert b.lent == 1 and b._free == 0
    B.STALL_S = 30.0   # (the other holder, which does not tick, is not lent out now)
    if cancelled:
        cancel.set()
    go.set()
    if cancelled:
        assert ticked.wait(5) and seen == [False], seen   # (gave up: no place now)
    else:
        wait_for(lambda: b.waiting() == 1, what="the holder waits again")
        assert not ticked.is_set()
    leave.set()
    o.join(5)
    a.join(5)
    assert seen == [not cancelled], seen
    assert b._free == 1 and not b._holders and b.waiting() == 0, (b._free, b._holders)


def _budget_urgent_function_fails():
    b = B.Budget(slots=1)
    asked: list = []

    def fails():
        asked.append(1)
        raise RuntimeError("the destination is gone")

    with b.slot("archive", urgent=fails):   # (asked as the place is taken: not urgent)
        assert b.holds() and b._local.held.urgent is False
    asked.clear()
    answers = iter([True])

    def once_then_fails():
        asked.append(1)
        try:
            return next(answers)
        except StopIteration:
            raise RuntimeError("the destination is gone") from None

    B.URGENT_LOOK_S = 0.0
    with b.slot("archive", urgent=once_then_fails):
        assert b._local.held.urgent is True
        b.tick()   # (asked again: it fails, so the work is not urgent any more)
        assert b.holds() and b._local.held.urgent is False and len(asked) == 2, asked
    assert b._free == 1


# ---------------------------------------------------------------------------- the CLI
def _cli(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = history_cli.main(list(args))
    return rc, out.getvalue()


def test_cli_edges():
    d = tempfile.mkdtemp(prefix="s2n_hist_mge_")
    try:
        key = mapping_key(A)
        folder = os.path.join(d, key)
        st = HistoryStore(folder, key, limit=4 * MB, segment_bytes=4096)
        for i in range(50):
            st.from_device(b"first %03d " % i + bytes(range(256)))
        head = st.chain_head().result(60)
        st.clear("admin").result(60)
        for i in range(10):
            st.from_device(b"after %03d" % i)
        st.close()
        rc, text = _cli("verify", folder, "--anchor", anchor_text(head))
        assert rc == 0 and "the chain head's segment was dropped since (not checked)" in text, \
            text
        # a crash's tail: the newest segment without its footer, cut in a block
        crashed = os.path.join(d, "crashed", key)
        shutil.copytree(folder, crashed)
        seq, path = list_segments(crashed)[-1]
        size = os.path.getsize(path)
        with open(path, "r+b") as fh:
            fh.truncate(size - 7)
        rc, text = _cli("verify", crashed)
        assert rc == 0 and "verified" in text and "\n  note: segment" in text \
            and "no whole block" in text, text
        # the line folders: a folder that is a line itself has none, a folder gone neither
        assert history_cli._lines(folder) == []
        assert history_cli._lines(os.path.join(d, "gone")) == []
        # export to the standard output, a CAN id and mask
        can_dir = os.path.join(d, "can")
        os.makedirs(can_dir)
        can_key = data.build_can(can_dir)
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="utf-8")
        with contextlib.redirect_stdout(out):
            rc = history_cli.main(["export", os.path.join(can_dir, can_key), "-f", "candump",
                                   "--can-id", "123", "--can-mask", "0x7FF"])
        out.flush()
        dump = raw.getvalue().decode()
        assert rc == 0 and "123#0102" in dump and "18FF50E5" not in dump \
            and "7E0" not in dump, dump
        rc, text = _cli("export", os.path.join(can_dir, can_key), "-f", "candump",
                        "--can-id", "not-hex")
        assert rc == 2 and "not a CAN identifier" in text, text
        # python -m ser2netweb.history.cli
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(
            [ROOT] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else []))}
        p = subprocess.run([sys.executable, "-m", "ser2netweb.history.cli", "verify",
                            os.path.join(d, "nothing-here")], capture_output=True, text=True,
                           env=env, cwd=d, timeout=60)
        assert p.returncode == 2 and "no such file or folder" in p.stderr, (p.returncode,
                                                                           p.stderr)
        p = subprocess.run([sys.executable, "-m", "ser2netweb.history.cli", "verify", folder],
                           capture_output=True, text=True, env=env, cwd=d, timeout=60)
        assert p.returncode == 0 and f"{key}: verified" in p.stdout, (p.returncode, p.stdout,
                                                                       p.stderr)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("CLI: a chain head whose segment was dropped, a crash's tail noted, export of one "
          "CAN id to the standard output, python -m ser2netweb.history.cli  OK")


def test_cli_paths_without_a_history():
    """`history verify` / `export` of what can't be read or holds no history: exit status 2,
    never "empty"."""
    d = tempfile.mkdtemp(prefix="s2n_hist_clip_")
    try:
        hist = os.path.join(d, "history")
        key = data.build_mapping(hist)
        other = os.path.join(d, "other.zip")
        with zipfile.ZipFile(other, "w") as zf:
            zf.writestr("readme.txt", "x")
        for path in (d, other):
            for args in (("verify", path), ("export", path, "-f", "csv")):
                rc, text = _cli(*args)
                assert rc == 2 and "holds no traffic history" in text, (args, rc, text)
        assert _cli("export", hist, "-f", "csv")[0] == 2   # (all lines: which one?)
        assert _cli("verify", hist)[0] == 0
        # a line whose oldest segments were all dropped is still "empty"
        empty = os.path.join(d, "e", key)
        os.makedirs(empty)
        write_manifest(empty, {"key": key, "label": "x", "kind": "mapping",
                               "anchor": ZERO_CHAIN.hex(), "anchor_seq": 1})
        rc, text = _cli("verify", empty)
        assert rc == 0 and "empty" in text, (rc, text)
        if os.name != "posix" or os.geteuid() == 0:
            print("SKIP: folders that can't be read (POSIX permissions, not root)")
            return
        line = os.path.join(hist, key)
        for shut, args in ((line, ("verify", line)), (line, ("verify", hist)),
                           (hist, ("verify", hist)), (line, ("export", line, "-f", "text")),
                           (hist, ("verify", line))):
            os.chmod(shut, 0)
            try:
                rc, text = _cli(*args)
            finally:
                os.chmod(shut, 0o700)
            assert rc == 2 and "empty" not in text, (args[0], rc, text)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("CLI: a folder that can't be read, another folder or .zip: exit status 2  OK")


def test_cli_output_file():
    """`history export -o`: the history itself is refused, a file that was there stays when
    the export fails, what is no regular file is never removed."""
    d = tempfile.mkdtemp(prefix="s2n_hist_clio_")
    try:
        key = data.build_many(d, n=1200)
        folder = os.path.join(d, key)
        zpath, kept = os.path.join(d, "plc.zip"), os.path.join(d, "kept.log")
        assert _cli("export", folder, "-f", "raw", "-o", zpath)[0] == 0
        with open(zpath, "rb") as fh:
            blob = fh.read()
        with open(kept, "wb") as fh:
            fh.write(b"earlier")

        def content(path: str) -> bytes:
            with open(path, "rb") as fh:
                return fh.read()

        rc, text = _cli("export", zpath, "-f", "text", "-o", zpath)
        assert rc == 2 and "the output is the history itself" in text, (rc, text)
        assert content(zpath) == blob
        seg = list_segments(folder)[0][1]
        for target in (seg, os.path.join(folder, "new.log")):
            rc, text = _cli("export", folder, "-f", "text", "-o", target)
            assert rc == 2 and "own folder" in text and not target.endswith("new.log") or \
                not os.path.exists(target), (rc, text)
        assert _cli("verify", folder)[0] == 0
        rc, text = _cli("export", zpath, "-f", "raw", "-o", kept)
        assert rc == 2 and content(kept) == b"earlier", (rc, text)
        whole = _cli("export", zpath, "-f", "jsonl", "-o", kept)
        assert whole[0] == 0 and len(content(kept).splitlines()) > 1200, whole
        # a damaged block on the way
        with open(kept, "wb") as fh:
            fh.write(b"earlier")
        with open(seg, "r+b") as fh:
            fh.seek(os.path.getsize(seg) // 2)
            byte = fh.read(1)
            fh.seek(-1, os.SEEK_CUR)
            fh.write(bytes([byte[0] ^ 0xFF]))
        assert _cli("export", folder, "-f", "text", "-o", kept)[0] == 2
        assert content(kept) == b"earlier"
        assert sorted(os.listdir(d)) == sorted(["kept.log", key, "plc.zip"]), os.listdir(d)
        if os.name == "posix" and os.geteuid() != 0:   # (root writes whatever the mode)
            closed = os.path.join(d, "closed")
            os.mkdir(closed)
            own = os.path.join(closed, "own.log")
            with open(own, "wb") as fh:
                fh.write(b"earlier")
            os.chmod(closed, 0o500)   # (nothing can be made beside it, it can be written)
            try:
                rc, text = _cli("export", folder, "-f", "text", "-o", own)
                assert rc == 2 and content(own) == b"earlier" and closed in text, (rc, text)
            finally:
                os.chmod(closed, 0o700)
        if os.name == "posix":   # (Windows: a path that long only with long paths enabled)
            # (a name so long that nothing can be added to it)
            long = os.path.join(d, "n" * 250 + ".log")
            assert _cli("export", zpath, "-f", "text", "-o", long)[0] == 0
            assert len(content(long)) > 1000
            link = os.path.join(d, "null")
            os.symlink("/dev/null", link)
            assert _cli("export", folder, "-f", "text", "-o", link)[0] == 2
            assert os.path.islink(link), "a link to /dev/null was removed"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("CLI: export -o never deletes or cuts a file it did not make  OK")


def main() -> None:
    t0 = time.monotonic()
    test_line_forwards_can_and_batches()
    test_start_on_a_folder_that_cant_be_used()
    test_follower_and_direct_config_edits()
    test_chain_heads_that_cant_be_written()
    test_store_opening_as_the_manager_closes()
    test_reading_and_settings_edges()
    test_dormant_folders_and_removal()
    test_budget_edges()
    test_cli_edges()
    test_cli_paths_without_a_history()
    test_cli_output_file()
    print(f"\nPASS: history manager / budget / CLI edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
