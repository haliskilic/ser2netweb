"""The CAN buses as part of the application's lifecycle (ser2netweb/can/manager.py), with a
stand-in for the hub (the hub itself has tests of its own):

  * apply(): a hub for each enabled bus (a copy of its settings, its own folder, its own
    logger: logs/can/<id>.log and all.log with its name), a live update for a change it can
    take, a fresh start for a change of its adapter, bus or record settings (or one it
    refuses), a stop for a bus switched off or gone;
  * the engine starts the CAN buses after the mappings and stops them before them, within
    their budget (side by side, STOP_TIMEOUT_S in all); a slow hub is logged and left;
  * with no CAN bus nothing runs or is written: no thread, no file, no log line;
  * a reload of config.json, a backup restore and an import reach the hubs; an operator's
    import leaves CAN buses out; the export has them;
  * the pruning of the mappings' logs and traces leaves the CAN folders alone, the CAN
    logs are trimmed like the mappings', and the start-up removes the files of buses that
    are gone;
  * adapters() lists what the backends find (a missing module adds nothing) and always the
    simulated bus; the status of a bus without a hub; audit records name the bus; a hub
    whose adapter is missing is asked to open it again.

Calls the web app in this process (no socket). Run: python3 tests/can/test_can_manager.py
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies

from ser2netweb import live, reload
from ser2netweb.can import manager as can_manager
from ser2netweb.can.backend import NotSupported
from ser2netweb.can.manager import STOP_TIMEOUT_S, CanApplied
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.state import AppState
from ser2netweb.web import auth

PW = "can-manager-pass-1"
CSRF = "can-manager-csrf"
ADMIN_TOKEN = "s2n_can-admin-token"
OP_TOKEN = "s2n_can-operator-token"


class StubHub:
    """What the manager needs of a hub (CAN_SPEC 4.0): records what it is asked."""
    made: list[StubHub] = []
    stop_s = 0.0          # how long stop() takes
    refuse_note = "restart please"   # update() refuses a bus with these notes

    def __init__(self, bus, *, backend_factory, log, audit, data_dir) -> None:
        self.bus, self.backend_factory, self.log, self.audit = bus, backend_factory, log, audit
        self.data_dir = data_dir
        self.calls: list = ["init"]
        self.state = "running"
        self.reopened = 0
        StubHub.made.append(self)

    def start(self) -> None:
        self.calls.append("start")

    def stop(self, timeout: float = 3.0) -> None:
        self.calls.append(("stop", timeout))
        time.sleep(self.stop_s)

    def update(self, bus) -> bool:
        self.calls.append("update")
        if bus.notes == self.refuse_note:
            return False
        self.bus = bus
        return True

    def snapshot(self) -> dict:
        return {"id": self.bus.id, "name": self.bus.name, "state": self.state}

    def reopen(self) -> None:
        self.reopened += 1
        self.state = "running"


def bus(bid: str, name: str = "", **over) -> dict:
    d = {"id": bid, "name": name or bid.upper(), "adapter": {"backend": "sim", "channel": "sim0"}}
    d.update(over)
    return d


def _close_loggers() -> None:
    for name in list(logging.root.manager.loggerDict):
        if name == "ser2net" or name.startswith("ser2net."):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)


class Env:
    """An AppState in a temporary data directory, with the stand-in hub and its log lines."""

    def __init__(self, config: dict) -> None:
        StubHub.made, StubHub.stop_s = [], 0.0
        self.dir = tempfile.mkdtemp(prefix="s2n_can_mgr_")
        self.state = AppState(ConfigStore(os.path.join(self.dir, "config.json")),
                              AppConfig.from_dict(config))
        self.state.can.hub_factory = StubHub
        self.lines: list[str] = []
        log = self.state.log
        self.state.log = lambda msg: (self.lines.append(msg), log(msg))[1]  # type: ignore[method-assign]
        self.loop = asyncio.new_event_loop()

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def apply(self) -> CanApplied:
        return self.run(self.state.can.apply(self.state.config.can_buses))

    def close(self) -> None:
        self.run(self.state.can.stop_all())
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.dir, ignore_errors=True)


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_apply():
    env = Env({"can_buses": [bus("a"), bus("b", enabled=False)]})
    try:
        cfg, can = env.state.config, env.state.can
        done = env.apply()
        assert done == CanApplied(started=["A"]), done
        hub = can.hub("a")
        assert hub is not None and can.hub("b") is None and len(StubHub.made) == 1
        assert hub.calls == ["init", "start"]
        assert hub.bus is not cfg.can_buses[0] and hub.bus.to_dict() == cfg.can_buses[0].to_dict()
        assert hub.data_dir == os.path.join(env.dir, "can", "a") and os.path.isdir(hub.data_dir)
        # its logger: logs/can/a.log, and all.log with its name; a warning says so
        hub.log.info("hub is up")
        hub.log.warning("careful: %s", "bus load high")
        assert "[A] hub is up" in env.lines and "[A] WARNING: careful: bus load high" in env.lines
        text = read(os.path.join(env.dir, "logs", "can", "a.log"))
        assert "hub is up" in text and "WARNING: careful: bus load high" in text, text
        assert hub.backend_factory is not None
        # the same settings: nothing; a change it takes: applied live, the same hub
        assert env.apply() == CanApplied()
        cfg.can_buses[0].tx.rate_limit = 50   # (in place, as an edit may do)
        assert env.apply() == CanApplied(updated=["A"]) and can.hub("a") is hub
        assert hub.calls[-1] == "update" and hub.bus.tx.rate_limit == 50
        assert hub.bus is not cfg.can_buses[0]
        cfg.can_buses[0].name = "Lab"
        assert env.apply() == CanApplied(updated=["Lab"])
        hub.log.info("renamed")
        assert "[Lab] renamed" in env.lines
        # its adapter, bus or record settings: a fresh start
        for change in (lambda b: setattr(b.bus, "bitrate", 250000),
                       lambda b: setattr(b.adapter, "channel", "sim1"),
                       lambda b: setattr(b.record, "ring_frames", 5000),
                       lambda b: setattr(b, "notes", StubHub.refuse_note)):
            old = can.hub("a")
            change(cfg.can_buses[0])
            assert env.apply() == CanApplied(restarted=["Lab"])
            new = can.hub("a")
            assert new is not old and ("stop", STOP_TIMEOUT_S) in old.calls, old.calls
            assert new.calls == ["init", "start"]
        assert "[Lab] started afresh: its adapter, bus or record settings changed" in env.lines
        # switched on, switched off, gone
        cfg.can_buses[1].enabled = True
        assert env.apply() == CanApplied(started=["B"]) and can.hub("b") is not None
        cfg.can_buses[1].enabled = False
        b_hub = can.hub("b")
        assert env.apply() == CanApplied(stopped=["B"]) and can.hub("b") is None
        assert ("stop", STOP_TIMEOUT_S) in b_hub.calls and "[B] stopped" in env.lines
        a_hub = can.hub("a")
        cfg.can_buses.clear()
        assert env.apply() == CanApplied(stopped=["Lab"]) and can.hub("a") is None
        assert ("stop", STOP_TIMEOUT_S) in a_hub.calls and can.loggers == {}
        # restart() on request
        cfg.can_buses.append(AppConfig.from_dict({"can_buses": [bus("c")]}).can_buses[0])
        env.apply()
        first = can.hub("c")
        assert env.run(can.restart("c")) == "" and can.hub("c") is not first
        assert env.run(can.restart("nope")) == "the CAN bus is not running"
    finally:
        env.close()
    print("apply: a hub per enabled bus (a copy, its folder, its log), live updates, a fresh "
          "start for adapter / bus / record, stops for buses off or gone  OK")


def test_status_and_errors():
    env = Env({"can_buses": [bus("a"), bus("b", enabled=False), bus("c")]})
    try:
        def broken(b, **kw):
            if b.id == "c":
                raise NotSupported("SocketCAN adapters are a Linux feature")
            return StubHub(b, **kw)

        env.state.can.hub_factory = broken
        done = env.apply()
        assert done.started == ["A"] and done.failed == [
            "C: SocketCAN adapters are a Linux feature"], done
        snap = {s["id"]: s for s in env.state.can.snapshot()}
        assert list(snap) == ["a", "b", "c"]
        services = snap["a"].pop("services")
        assert snap["a"] == {"id": "a", "name": "A", "state": "running"}
        assert list(services) == ["socketcand", "slcan", "cannelloni", "pcap"], services
        assert services["slcan"]["state"] == "stopped" and not services["slcan"]["enabled"]
        assert snap["b"]["state"] == "stopped" and snap["b"]["error"] == ""
        assert snap["c"]["state"] == "error" and "Linux feature" in snap["c"]["error"]
        for key in ("adapter", "link", "settings", "rates", "totals", "tx", "sessions", "locks",
                    "periodic", "ring", "since", "services"):
            assert key in snap["b"], key
        assert snap["b"]["settings"]["wanted"]["bitrate"] == 500000
        assert "[C] ERROR: could not be started: SocketCAN adapters are a Linux feature" in \
            env.lines
        assert env.state.can.status("c")["state"] == "error"
        assert env.state.can.status("zz") is None
        json.dumps(env.state.can.snapshot())
        # the health report: what the system says is kept a while, the open adapters are
        # always the ones now (a report made before the buses ran named none)
        from ser2netweb.can.backend import LinkInfo
        first = env.state.can.health()
        StubHub.link = lambda self: LinkInfo(name="can0", hardware="Kvaser Leaf v3",
                                             detail={"firmware": "3.38.774"})
        try:
            later = env.state.can.health()
        finally:
            del StubHub.link
        assert later["time"] == first["time"], "the system part is cached"
        assert [a["firmware"] for a in later["adapters_open"]] == ["3.38.774"], later
    finally:
        env.close()
    print("status: a hub's snapshot, else one of the same shape (stopped, or error and why); "
          "the health report's open adapters are the ones now  OK")


def test_start_stop_order():
    env = Env({"can_buses": [bus("a")]})
    try:
        order: list[str] = []
        st = env.state

        def recorded(name, fn):
            async def call(*args, **kw):
                order.append(name)
                return await fn(*args, **kw)
            return call

        st.supervisor.start_all = recorded("mappings start", st.supervisor.start_all)
        st.supervisor.stop_all = recorded("mappings stop", st.supervisor.stop_all)
        st.can.start_all = recorded("can start", st.can.start_all)
        st.can.stop_all = recorded("can stop", st.can.stop_all)
        prune = st.can.prune_files
        st.can.prune_files = lambda: (order.append("can prune"), prune())[1]
        env.run(st.start_engine())
        assert st.can.hub("a") is not None
        env.run(st.stop_engine())
        assert order == ["can prune", "mappings start", "can start", "can stop",
                         "mappings stop"], order
        stops = [c for c in StubHub.made[0].calls if c[0] == "stop"]
        assert st.can.hub("a") is None and len(stops) == 1 and 0 < stops[0][1] <= STOP_TIMEOUT_S
    finally:
        env.close()
    print("the engine starts the CAN buses after the mappings and stops them before  OK")


def test_stop_budget():
    assert STOP_TIMEOUT_S <= 3.0
    env = Env({"can_buses": [bus("a"), bus("b"), bus("c")]})
    try:
        env.run(env.state.can.start_all())
        StubHub.stop_s = 4.0
        t0 = time.monotonic()
        env.run(env.state.can.stop_all(timeout=1.0))
        took = time.monotonic() - t0
        assert 0.9 <= took < 3.0, f"side by side within the budget: {took:.1f} s"
        assert any("stopping: 3 CAN bus(es) did not stop within 1 s, left to finish on their "
                   "own: A, B, C" in line for line in env.lines), env.lines
        # stopped: nothing starts until start_all
        assert env.apply() == CanApplied() and env.state.can.hub("a") is None
        StubHub.stop_s = 0.0
        env.run(env.state.can.start_all())
        assert env.state.can.hub("a") is not None
        end = time.monotonic() + 10
        while any(t.name.startswith("can-stop-") for t in threading.enumerate()):
            assert time.monotonic() < end, "the slow stops never ended"
            time.sleep(0.1)
    finally:
        env.close()
    print(f"stop_all: side by side, at most its budget ({STOP_TIMEOUT_S:g} s), a slow hub "
          "logged and left  OK")


def test_nothing_without_buses():
    env = Env({})
    threads = set(threading.enumerate())   # (AppState's own: the console log writer)
    try:
        can = env.state.can
        can.prune_files()
        env.run(can.start_all())
        assert env.apply() == CanApplied()
        assert can.snapshot() == [] and can.hub("x") is None
        env.run(env.state.run_log_maintenance())
        env.run(can.stop_all())
        assert set(threading.enumerate()) == threads, set(threading.enumerate()) - threads
        assert can._watch_task is None
        assert not os.path.exists(os.path.join(env.dir, "can"))
        assert not os.path.exists(os.path.join(env.dir, "logs", "can"))
        assert not os.path.exists(os.path.join(env.dir, "traces", "can"))
        assert not [ln for ln in env.lines if "CAN" in ln or "can" in ln.split()], env.lines
    finally:
        env.close()
    print("no CAN bus: no thread, no task, no file, no log line  OK")


def test_reload_reaches_the_manager():
    env = Env({})
    try:
        st = env.state
        st.store.save(st.config)

        def write(**change):
            doc = json.loads(read(st.store.path))
            doc.update(change)
            with open(st.store.path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            return env.run(reload.reload_config(st, "test"))

        ok, text = write(can_buses=[bus("a", "lab")])
        assert ok and "CAN buses added: lab" in text, text
        hub = st.can.hub("a")
        assert hub is not None and st.config.get_can_bus("a").name == "lab"
        ok, text = write(can_buses=[bus("a", "lab", tx={"rate_limit": 10})])
        assert ok and "CAN buses changed: lab" in text and st.can.hub("a") is hub, text
        assert hub.bus.tx.rate_limit == 10
        ok, text = write(can_buses=[bus("a", "lab", bus={"bitrate": 125000})])
        assert ok and st.can.hub("a") is not hub, text
        # what an edit can't take is refused, and nothing changes
        hub = st.can.hub("a")
        ok, text = write(can_buses=[{**bus("a", bus={"bitrate": 125000}), "name": ""}])
        assert not ok and "CAN bus 'a': A CAN bus needs a name." in text, text
        port = st.config.admin_ui.port
        ok, text = write(can_buses=[bus("a", "lab", bus={"bitrate": 125000}, services={
            "slcan": {"enabled": True, "bind_ip": "0.0.0.0", "port": port}})])
        assert not ok and "is the admin UI's port" in text, text
        assert st.can.hub("a") is hub and st.config.get_can_bus("a").name == "lab"
        kept = st.config.get_can_bus("a")
        ok, text = write(can_buses=[bus("a", "lab", bus={"bitrate": 125000})],
                         session_timeout_s=3600)
        assert ok and st.config.get_can_bus("a") is kept, "an unchanged bus keeps its object"
        ok, text = write(can_buses=[])
        assert ok and "CAN buses removed: lab" in text and st.can.hub("a") is None, text
        assert "can_buses" not in reload._parts(st.config)
    finally:
        env.close()
    print("a reload of config.json adds, updates, restarts and removes hubs; refuses a bus an "
          "edit couldn't save  OK")


def _sign_in(a: App) -> dict:
    st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    jar = f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"
    return {"Cookie": jar, "X-CSRF-Token": CSRF}


def _app_config() -> dict:
    return {"users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                       "role": "admin", "pwd_version": 1}],
            "api_token_hash": auth.hash_token(ADMIN_TOKEN), "api_token_role": "admin",
            "api_tokens": [{"id": "0123456789abcdef", "name": "ops",
                            "sha256": auth.hash_token(OP_TOKEN), "role": "operator"}],
            "can_buses": [bus("a", "lab")]}


def test_restore_import_export():
    StubHub.made, StubHub.stop_s = [], 0.0
    with App(_app_config()) as a:
        st = a.state
        st.can.hub_factory = StubHub
        run = a.loop.run_until_complete
        run(st.can.start_all())
        first = st.can.hub("a")
        st.store.save(st.config)   # a backup with the bus

        async def drop():
            async with st.edit_config():
                st.config.can_buses.clear()
            await st.can.apply(st.config.can_buses)
            # (a deletion is live, ser2netweb/live.py: here saved as default too)
            await live.save_default(st, mappings=(), can_buses=None)

        run(drop())
        assert st.can.hub("a") is None and ("stop", STOP_TIMEOUT_S) in first.calls
        name = next(n for n in st.store.backup_names()
                    if "can_buses" in json.loads(st.store.read_backup(n)))
        h = _sign_in(a)
        status, _h, body = a.call("POST", "/settings/backups/restore",
                                  fields={"name": name, "_csrf": CSRF}, headers=h)
        assert status in (200, 303), (status, body[:300])
        assert st.config.get_can_bus("a") is not None and st.can.hub("a") not in (None, first)
        # the export has the CAN buses
        status, _h, body = a.call("GET", "/settings/config/export", headers=h)
        doc = json.loads(body)
        assert status == 200 and [b["id"] for b in doc["can_buses"]] == ["a"], body[:300]
        # an import: an operator's token leaves them out, an admin's imports them
        doc["can_buses"][0]["bus"]["bitrate"] = 250000
        doc["can_buses"][0]["tx"]["enabled"] = True
        doc["can_buses"].append(bus("n", "new-bus"))

        def api(token, query, body_doc):
            status, _h, text = a.call("POST", f"/api/v1/import?{query}", json_body=body_doc,
                                      headers={"Authorization": f"Bearer {token}"})
            return status, json.loads(text)

        status, ans = api(OP_TOKEN, "mode=merge", doc)
        assert status == 200 and ans["applied"] and "can_buses" not in ans, ans
        assert any("CAN buses are left out" in w for w in ans["warnings"]), ans["warnings"]
        assert [b.id for b in st.config.can_buses] == ["a"]
        assert st.config.can_buses[0].bus.bitrate == 500000
        status, ans = api(ADMIN_TOKEN, "mode=merge&dry_run=true", doc)
        assert status == 200 and ans["valid"] and ans["can_buses"] == 2, ans
        rows = [r for r in ans["rows"] if r.get("can")]
        assert [(r["name"], r["action"]) for r in rows] == [("lab", "update"), ("new-bus", "add")]
        changes = {c["what"]: c for c in rows[0]["changes"]}
        assert changes["Bit rate"]["after"] == "250000 bit/s" and changes["Transmission"]["security"]
        hub = st.can.hub("a")
        status, ans = api(ADMIN_TOKEN, "mode=merge", doc)
        assert status == 200 and ans["applied"], ans
        assert [b.id for b in st.config.can_buses] == ["a", "n"]
        assert st.can.hub("a") is not hub and st.can.hub("n") is not None
        assert st.config.can_buses[0].bus.bitrate == 250000
        # a file without can_buses leaves them as they are, even in replace mode
        status, ans = api(ADMIN_TOKEN, "mode=replace", {"mappings": []})
        assert status == 200 and ans["applied"] and len(st.config.can_buses) == 2, ans
        # a bus that clashes is refused, nothing changes
        clash = dict(doc, can_buses=[bus("x", "x", services={"slcan": {
            "enabled": True, "bind_ip": "0.0.0.0", "port": st.config.admin_ui.port}})])
        status, ans = api(ADMIN_TOKEN, "mode=merge", clash)
        assert status == 400 and "admin UI's port" in ans["detail"], ans
        assert len(st.config.can_buses) == 2
        # replace with the file's buses
        status, ans = api(ADMIN_TOKEN, "mode=replace", dict(doc, can_buses=[bus("z", "only")]))
        assert status == 200 and [b.id for b in st.config.can_buses] == ["z"], ans
        assert st.can.hub("a") is None and st.can.hub("n") is None and st.can.hub("z")
        rows = [(r["name"], r["action"]) for r in ans["rows"] if r.get("can")]
        assert rows == [("only", "add"), ("lab", "remove"), ("new-bus", "remove")], rows
    print("a backup restore and an import reach the hubs; an operator's import leaves CAN "
          "buses out; the export has them  OK")


def _touch(path: str, text: str = "x\n", age_days: float = 0) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if age_days:
        t = time.time() - age_days * 86400
        os.utime(path, (t, t))


def test_pruning():
    env = Env({"can_buses": [bus("a")], "trace_max_age_days": 1, "log_max_age_days": 1})
    try:
        st, d = env.state, env.dir
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 30 * 86400))
        new = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        ours = [os.path.join(d, "can", "a", "state.json"),
                os.path.join(d, "traces", "can", "a-trace.log"),
                os.path.join(d, "traces", "can", "a", "part1.blf")]
        gone = [os.path.join(d, "can", "gone", "state.json"),
                os.path.join(d, "logs", "can", "gone.log"),
                os.path.join(d, "traces", "can", "gone-trace.log"),
                os.path.join(d, "traces", "can", "gone", "part1.blf")]
        strangers = [os.path.join(d, "logs", "can", "not an id.log"),
                     os.path.join(d, "traces", "can", "README")]
        for p in ours + gone + strangers:
            _touch(p, age_days=40)
        _touch(os.path.join(d, "can", can_manager.CAN_DIR_MARK))   # (as a hub leaves it)
        log_a = os.path.join(d, "logs", "can", "a.log")
        _touch(log_a, f"{old} OLD LINE\n{new} NEW LINE\n", age_days=40)
        _touch(os.path.join(d, "logs", "nomapping.log"))
        # the mappings' pruning and retention don't look into the CAN folders
        st.prune_mapping_logs()
        st.prune_orphan_traces()
        assert env.run(st.run_trace_maintenance()) == 0
        assert "can" not in st.traced_mapping_ids()
        assert not os.path.exists(os.path.join(d, "logs", "nomapping.log"))
        for p in ours + gone + strangers + [log_a]:
            assert os.path.exists(p), p
        # the CAN logs are trimmed as the mappings' are
        env.run(st.run_log_maintenance())
        assert read(log_a) == f"{new} NEW LINE\n", read(log_a)
        assert any("log maintenance: trimmed can/a.log" in ln for ln in env.lines), env.lines
        # the start-up removes the files of buses that are gone, nothing else
        st.can.prune_files()
        for p in ours + strangers + [log_a]:
            assert os.path.exists(p), p
        for p in gone:
            assert not os.path.exists(p), p
        assert not os.path.exists(os.path.join(d, "can", "gone"))
        assert "removed the files of 1 CAN bus(es) that no longer exist" in env.lines
        # a can/ folder ser2netweb did not make (a data folder chosen with --config, with
        # a project's can/ in it) is left alone; the CAN logs and traces still go
        os.remove(os.path.join(d, "can", can_manager.CAN_DIR_MARK))
        theirs = [os.path.join(d, "can", "dbc", "car.dbc"),
                  os.path.join(d, "can", "project_x", "notes.txt")]
        for p in theirs:
            _touch(p)
        _touch(os.path.join(d, "logs", "can", "dbc.log"))
        st.can.prune_files()
        for p in theirs:
            assert os.path.exists(p), p
        assert not os.path.exists(os.path.join(d, "logs", "can", "dbc.log"))
        with open(os.path.join(d, "can", can_manager.CAN_DIR_MARK), "w"):
            pass
        # a bus deleted: its files go
        st.can.delete_files("a")
        for p in ours + [log_a]:
            assert not os.path.exists(p), p
        assert os.path.isdir(os.path.join(d, "can")) and os.path.exists(strangers[0])
        st.can.delete_files("../etc")   # (only valid ids name files)
    finally:
        env.close()
    print("the mappings' pruning leaves the CAN folders alone; CAN logs trimmed; files of buses "
          "that are gone removed at start-up, a deleted bus's at once  OK")


def test_adapters():
    env = Env({})
    names = ("ser2netweb.can.socketcan", "ser2netweb.can.pythoncan")
    real = {n: sys.modules.get(n) for n in names}
    try:
        listed = env.state.can.adapters()
        assert listed[-1]["backend"] == "sim" and listed[-1]["channel"] == "sim0"
        assert all({"backend", "channel", "name", "hardware", "caps"} <= set(e) for e in listed)

        @dataclasses.dataclass
        class Found:
            channel: str
            driver: str
            caps: frozenset

        linux = types.ModuleType(names[0])
        linux.list_adapters = lambda: [{"channel": "can0", "driver": "gs_usb",  # type: ignore[attr-defined]
                                        "caps": frozenset({"fd", "listen-only"})},
                                       Found("can1", "kvaser_usb", frozenset()), "junk"]
        win = types.ModuleType(names[1])

        def missing():
            raise NotSupported("python-can is not installed")

        win.list_adapters = missing  # type: ignore[attr-defined]
        sys.modules.update({names[0]: linux, names[1]: win})
        listed = env.state.can.adapters()
        if sys.platform.startswith("linux"):
            assert [(e["backend"], e["channel"], e["driver"], e["caps"]) for e in listed[:2]] == [
                ("socketcan", "can0", "gs_usb", ["fd", "listen-only"]),
                ("socketcan", "can1", "kvaser_usb", [])], listed
            assert len(listed) == 3
        else:
            assert len(listed) == 1
        json.dumps(listed)

        def broken():
            raise RuntimeError("bus scan crashed")

        win.list_adapters = broken  # type: ignore[attr-defined]
        assert env.state.can.adapters()[-1]["backend"] == "sim"
        assert any("listing the pythoncan adapters failed" in ln for ln in env.lines), env.lines
        del win.list_adapters  # a module without the function: none
        assert env.state.can.adapters()[-1]["backend"] == "sim"
    finally:
        for n, module in real.items():
            if module is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = module
        env.close()
    print("adapters: what the backends list (normalised), none from a missing one, always the "
          "simulated bus  OK")


def test_health_for_the_bus():
    """A bus's diagnosis carries the health findings of its own backend only: none for a
    simulated bus, python-can's for a python-can bus, the SocketCAN ones for SocketCAN."""
    from ser2netweb.can.config import CanBusConfig
    from ser2netweb.can.manager import _health_for
    health = {"platform": "linux", "findings": [
        {"code": "no-helper"}, {"code": "python-can-missing"}, {"code": "module-missing"}]}

    def codes(backend):
        bus = CanBusConfig(name="b")
        bus.adapter.backend = backend
        return [f["code"] for f in _health_for(health, bus)["findings"]]

    assert codes("sim") == [], "a simulated bus needs neither the helper nor a driver"
    assert codes("pythoncan") == ["python-can-missing"]
    assert codes("socketcan") == ["no-helper", "module-missing"]
    assert _health_for(None, CanBusConfig(name="b")) is None
    assert _health_for(health, None) is health
    print("diagnosis: the health findings of the bus's own backend only (none for a "
          "simulated bus)  OK")


def test_audit_and_watch():
    env = Env({"can_buses": [bus("a", "lab")]})
    watch_s = can_manager.WATCH_S
    can_manager.WATCH_S = 0.05
    try:
        env.apply()
        hub = env.state.can.hub("a")
        hub.audit("op", "can_send", "5 frames, ids 123", "10.0.0.5:40000")
        hub.audit("admin", "can_lock", "", "")
        records = env.state.read_audit()
        assert records[1] == {"time": records[1]["time"], "ip": "10.0.0.5:40000",
                              "action": "can_send", "detail": "lab: 5 frames, ids 123",
                              "user": "op"}, records
        assert records[0]["ip"] == "local" and records[0]["detail"] == "lab"
        hub.state = "adapter-missing"
        end = time.monotonic() + 10
        while not hub.reopened:
            assert time.monotonic() < end, "the missing adapter was never opened again"
            env.run(asyncio.sleep(0.05))
        assert hub.state == "running"
        env.state.config.can_buses.clear()
        env.apply()
        assert env.state.can._watch_task is None, "the watch ends with the last hub"
    finally:
        can_manager.WATCH_S = watch_s
        env.close()
    print("audit records name the bus; a hub whose adapter is missing is asked to open it "
          "again  OK")


def main():
    test_nothing_without_buses()
    test_apply()
    test_status_and_errors()
    test_start_stop_order()
    test_stop_budget()
    test_reload_reaches_the_manager()
    test_restore_import_export()
    test_pruning()
    test_adapters()
    test_health_for_the_bus()
    test_audit_and_watch()
    print("\nPASS: CAN buses in the application's lifecycle")


if __name__ == "__main__":
    main()
