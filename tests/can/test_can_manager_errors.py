"""How the CAN buses' manager (ser2netweb/can/manager.py) carries on when a part of a bus
fails, with stand-ins for the hub, its extras (signals, alerts, MQTT) and its network
services:

  * a hub whose status raises is shown as "error" with the reason; a hub that refuses a
    live update by raising starts afresh (logged); a hub whose stop raises is logged and
    the others stop; one without reopen() is skipped by the watch, one whose status raises
    there is logged and the watch goes on;
  * the extras: their start, live update, status and sampling raise: the bus runs on, each
    failure is logged in the bus's log (status: extras_error);
  * the network services: their apply and stop raise (logged, the other buses go on); a
    set that ends up with no service is dropped;
  * the lending service's apply raising, the traffic history's store that can't be opened,
    the health report failing (diagnosis and the start-up lines): logged, nothing stops;
  * the bus's log file that can't be opened (logs/can is a file): logged, all.log still
    has its lines; the handlers of an earlier logger of the same bus are closed even when
    closing raises; a line all.log can't take goes to logging's error handler;
  * end_lend() for a bus that is gone, switched off or running starts nothing; the error of
    a bus that is gone is forgotten; a lease's end gives the network services the new hub; a
    lease that ended before its hub stopped is refused; extras that stop slowly are left to
    finish; the locks of a bus hold over its restart, stop and start; db_folder() makes the folder and marks <data>/can;
    adapters() without the python-can module lists the others; an adapter entry from a
    named tuple or a dataclass gets every key, anything else is left out.

Calls the manager in this process. Run: python3 tests/can/test_can_manager_errors.py
"""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.can.test_can_manager import Env, StubHub, bus

from ser2netweb.can import extras as can_extras
from ser2netweb.can import manager as can_manager
from ser2netweb.can import services as can_services
from ser2netweb.can.lend import LendError
from ser2netweb.can.manager import CAN_DIR_MARK, CanApplied, _adapter_entry, _ToAllLog
from ser2netweb.config import ApiToken


def _until(env: Env, predicate, timeout: float = 10.0, what: str = "") -> None:
    """Run the env's loop until `predicate()` holds."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        env.run(asyncio.sleep(0.02))


def _bus_log(env: Env, bid: str) -> str:
    path = os.path.join(env.dir, "logs", "can", f"{bid}.log")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class FakeExtras:
    """What the manager needs of a bus's extras; `fail` names the calls that raise."""
    made: list = []
    fail: set = set()

    def __init__(self, hub, bus, *, log, emit=None, traces_dir="", busy_files=None) -> None:
        self.hub, self.bus, self.calls = hub, bus, []
        FakeExtras.made.append(self)

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name in FakeExtras.fail:
            raise RuntimeError(f"{name} broke")

    async def start(self) -> None:
        self._call("start")

    async def update(self, bus) -> None:
        self._call("update")

    async def stop(self) -> None:
        self._call("stop")

    def sample(self) -> None:
        self._call("sample")

    def status_parts(self) -> dict:
        self._call("status_parts")
        return {"signals": {"running": True}}


class SessionHub(StubHub):
    """A stand-in hub with sessions: the manager starts extras beside it."""

    def open_session(self, *a, **kw):   # (never called: the extras are a stand-in too)
        raise AssertionError("not used")


class FakeServices:
    """What the manager needs of a bus's network services (services.ServiceSet)."""
    made: list = []
    fail: set = set()
    keep = True    # apply() leaves a service running

    def __init__(self, bid, log) -> None:
        self.bid, self.services, self.calls = bid, {}, []
        FakeServices.made.append(self)

    async def apply(self, bus, hub) -> None:
        self.calls.append("apply")
        if "apply" in FakeServices.fail:
            raise OSError("port taken")
        self.services = {"slcan": object()} if FakeServices.keep else {}

    async def stop(self) -> None:
        self.calls.append("stop")
        if "stop" in FakeServices.fail:
            raise OSError("listener stuck")

    def detach(self) -> None:
        self.calls.append("detach")


class Patched:
    """Module attributes replaced for one test."""

    def __init__(self, *items) -> None:
        self.items = items
        self.saved: list = []

    def __enter__(self) -> Patched:
        for obj, name, value in self.items:
            self.saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)
        return self

    def __exit__(self, *exc) -> None:
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)


def test_extras_fail():
    FakeExtras.made, FakeExtras.fail = [], {"start", "update", "status_parts", "sample"}
    with Patched((can_extras, "BusExtras", FakeExtras), (can_manager, "OBSERVE_S", 0.02)):
        env = Env({"can_buses": [bus("a", "lab")]})
        try:
            env.state.can.hub_factory = SessionHub
            assert env.apply() == CanApplied(started=["lab"])
            x = FakeExtras.made[0]
            assert x.calls == ["start"] and env.state.can.extras("a") is x
            assert "its signals, alerts or MQTT could not be started: RuntimeError('start " \
                   "broke')" in _bus_log(env, "a")
            # their status: the bus's still comes, with why theirs did not
            snap = env.state.can.status("a")
            assert snap["state"] == "running" and snap["extras_error"] == "status_parts broke"
            # a live update they choke on: logged, the hub keeps the new settings
            env.state.config.can_buses[0].tx.rate_limit = 7
            assert env.apply() == CanApplied(updated=["lab"])
            assert env.state.can.hub("a").bus.tx.rate_limit == 7 and "update" in x.calls
            assert "the new settings did not reach its signals, alerts or MQTT: " \
                   "RuntimeError('update broke')" in _bus_log(env, "a")
            # the sampling for the diagnosis: logged, and it goes on sampling
            _until(env, lambda: x.calls.count("sample") >= 2, what="two samples")
            assert any("[lab] ERROR: sampling its status for the diagnosis failed: "
                       "RuntimeError('sample broke')" in ln for ln in env.lines), env.lines[-5:]
        finally:
            env.close()
            FakeExtras.fail = set()
        assert "stop" in x.calls, x.calls
    print("extras that fail to start, update, report or sample: logged, the bus runs on, its "
          "status says why theirs is missing  OK")


def test_hub_fails():
    class Broken(StubHub):
        snapshot_error = ""
        update_error = ""
        stop_error = ""

        def snapshot(self):
            if self.snapshot_error:
                raise RuntimeError(self.snapshot_error)
            return super().snapshot()

        def update(self, bus):
            if self.update_error:
                raise ValueError(self.update_error)
            return super().update(bus)

        def stop(self, timeout=3.0):
            super().stop(timeout)
            if self.stop_error:
                raise OSError(self.stop_error)

    env = Env({"can_buses": [bus("a", "lab"), bus("b", "other")]})
    try:
        env.state.can.hub_factory = Broken
        env.apply()
        hub = env.state.can.hub("a")
        hub.snapshot_error = "driver gone"
        snap = env.state.can.status("a")
        assert snap["state"] == "error" and snap["error"] == "no status: driver gone", snap
        assert env.state.can.status("b")["state"] == "running"
        # a live update that raises: a fresh start instead
        hub.update_error = "can't take that"
        env.state.config.can_buses[0].tx.rate_limit = 9
        assert env.apply() == CanApplied(restarted=["lab"])
        new = env.state.can.hub("a")
        assert new is not hub and new.bus.tx.rate_limit == 9
        assert any(c[0] == "stop" for c in hub.calls if isinstance(c, tuple)), hub.calls
        assert "the new settings could not be applied live (can't take that): it starts " \
               "afresh" in _bus_log(env, "a")
        # a stop that raises: logged by name, the other bus stops all the same
        new.stop_error = "socket wedged"
        other = env.state.can.hub("b")
        env.state.config.can_buses.clear()
        done = env.apply()
        assert sorted(done.stopped) == ["lab", "other"] and not done.failed, done
        assert any(c[0] == "stop" for c in other.calls if isinstance(c, tuple))
        assert "[lab] ERROR: stopping it failed: OSError('socket wedged')" in env.lines
    finally:
        env.close()
    print("a hub whose status raises shows as error with why; one that raises on a live "
          "update starts afresh; one whose stop raises is logged and the others stop  OK")


def test_watch():
    class NoReopen(StubHub):
        reopen = None   # (a stand-in without it: the watch leaves it alone)

    class Missing(StubHub):
        def snapshot(self):
            raise RuntimeError("no snapshot now")

    made = iter([NoReopen, Missing])
    watch_s = can_manager.WATCH_S
    can_manager.WATCH_S = 0.02
    env = Env({"can_buses": [bus("a", "plain"), bus("b", "broken")]})
    try:
        env.state.can.hub_factory = lambda *a, **kw: next(made)(*a, **kw)
        env.apply()
        _until(env, lambda: sum("[broken] ERROR: opening its adapter again failed" in ln
                                for ln in env.lines) >= 2, what="the watch going on")
        assert not any("[plain]" in ln for ln in env.lines), env.lines
        assert env.state.can.hub("a").reopened == 0
    finally:
        env.close()
        can_manager.WATCH_S = watch_s
    print("the watch skips a hub without reopen(), logs one whose status raises and goes on  "
          "OK")


def test_services_fail():
    FakeServices.made, FakeServices.fail, FakeServices.keep = [], {"apply"}, True
    with Patched((can_services, "ServiceSet", FakeServices),
                 (can_services, "any_wanted", lambda b: True)):
        env = Env({"can_buses": [bus("a", "lab"), bus("b", "other")]})
        try:
            env.apply()
            assert [s.bid for s in FakeServices.made] == ["a", "b"]
            assert "its network services failed: OSError('port taken')" in _bus_log(env, "a")
            # (with none running after a failed apply, the set is dropped: made again)
            FakeServices.fail = set()
            env.state.config.can_buses[0].notes = "again"
            env.apply()
            assert [s.bid for s in FakeServices.made] == ["a", "b", "a", "b"]
            a_set = FakeServices.made[2]
            # a stop that raises: logged with the bus's name
            FakeServices.fail = {"stop"}
            env.state.config.can_buses[0].enabled = False
            assert env.apply() == CanApplied(stopped=["lab"])
            assert a_set.calls[-2:] == ["detach", "stop"], a_set.calls
            assert "[lab] ERROR: stopping its network services failed: " \
                   "OSError('listener stuck')" in env.lines
            # a set whose apply leaves no service is not kept
            FakeServices.fail, FakeServices.keep = set(), False
            env.state.config.can_buses[0].enabled = True
            env.apply()
            assert FakeServices.made[-1].bid == "a" and FakeServices.made[-1].calls == ["apply"]
            assert "a" not in env.state.can._services and "b" not in env.state.can._services
        finally:
            FakeServices.fail = set()
            env.close()
    print("network services whose apply or stop raises are logged (the others go on); a "
          "set left without a service is dropped  OK")


def test_lend_history_health_fail():
    env = Env({"can_buses": [bus("a", "lab")]})
    try:
        can = env.state.can

        async def lend_broke(buses):
            raise RuntimeError("usbip listener")

        async def history_broke(key):
            raise OSError("disk full")

        can.lend.apply = lend_broke
        env.state.history.ensure = history_broke
        assert env.apply() == CanApplied(started=["lab"])
        assert "CAN lending: applying the settings failed: RuntimeError('usbip listener')" in \
            env.lines
        assert "CAN bus a: its traffic history could not be opened: OSError('disk full')" in \
            env.lines

        def health_broke(refresh=False):
            raise RuntimeError("probe failed")

        can.health = health_broke
        findings = can.diagnosis("a")
        assert isinstance(findings, list)
        assert "CAN: the health report failed: RuntimeError('probe failed')" in env.lines
        env.lines.clear()
        env.run(can._log_health())
        assert env.lines == ["CAN: the health report failed: RuntimeError('probe failed')"]
    finally:
        env.close()
    print("lending, the traffic history's store and the health report failing are logged; "
          "the bus starts and the diagnosis answers  OK")


def test_starter_of_a_job():
    """A job that sends ends once whoever started it may not transmit any more."""
    env = Env({"can_buses": [bus("a", "lab")]})
    try:
        env.apply()
        can, revoked = env.state.can, []

        def job(who, transmits=True, finished=False):
            return SimpleNamespace(id="t1", kind="replay", starter=who, transmits=transmits,
                                   finished=finished, hub=can.hub("a"), revoke=revoked.append)
        gone = SimpleNamespace(label="api-token:robot", token="", account="", user="x")
        jobs = [job(gone), job(None), job(gone, transmits=False), job(gone, finished=True)]
        can.jobs.jobs = lambda bus_id=None: jobs
        can._watch_starters()
        assert revoked == ["api-token:robot may not transmit any more."], revoked
        env.state.config.api_tokens.append(ApiToken(name="robot", role="operator", sha256="0" * 64))
        can._watch_starters()
        assert len(revoked) == 1, "it may again"
    finally:
        del can.jobs.jobs
        env.close()
    print("a job that sends ends with its starter's right to transmit  OK")


def test_logs_that_fail():
    env = Env({"can_buses": [bus("a", "lab")]})
    try:
        # logs/can is a file: the bus's log can't be opened, all.log has its lines
        os.makedirs(os.path.join(env.dir, "logs"), exist_ok=True)
        with open(os.path.join(env.dir, "logs", "can"), "w", encoding="utf-8") as fh:
            fh.write("not a folder")
        # (and a logger of an earlier state in this process, with a handler that won't close)
        old = logging.getLogger("ser2net.can.a")
        closed = []

        class Sticky(logging.Handler):
            def emit(self, record):
                pass

            def close(self):
                closed.append(True)
                raise OSError("won't close")

        sticky = Sticky()
        old.addHandler(sticky)
        env.apply()
        lg = env.state.can.loggers["a"]
        assert closed and sticky not in lg.handlers
        assert any("could not open the log of CAN bus 'a'" in ln for ln in env.lines), env.lines
        env.state.can.hub("a").log.info("still logged")
        assert "[lab] still logged" in env.lines
    finally:
        env.close()
    # the file itself can't be opened (another account's): the bus receives all the same
    env = Env({"can_buses": [bus("a", "lab")]})
    try:
        os.makedirs(env.state.can.log_path("a"))    # (a folder: refused to every account)
        env.apply()
        _until(env, lambda: env.state.can.hub("a").state == "running", what="running")
        env.state.can.hub("a").log.info("one more")
        # (however this Python's FileHandler tells an error of the opening)
        assert sum("could not open the log of CAN bus 'a'" in ln for ln in env.lines) == 1, \
            env.lines
        assert "[lab] one more" in env.lines
    finally:
        env.close()
    # a line all.log can't take: logging's error handler, not an exception
    errors = []

    class Recording(_ToAllLog):
        def handleError(self, record):
            errors.append(record.getMessage())

    def broken(line):
        raise OSError("all.log gone")

    Recording(broken, "lab").emit(logging.LogRecord("x", logging.INFO, "", 0, "hello", (), None))
    assert errors == ["hello"]
    print("a bus log that can't be opened is logged (all.log goes on); an earlier logger's "
          "handlers are closed even when that raises; a failing all.log line is handled  OK")


def test_lend_end_and_leftovers():
    class Fails(StubHub):
        def start(self):
            raise RuntimeError("no adapter")

    env = Env({"can_buses": [bus("a", "lab"), bus("b", "off", enabled=False)]})
    try:
        can = env.state.can
        env.state.can.hub_factory = Fails
        done = env.apply()
        assert done.failed == ["lab: no adapter"] and can.status("a")["error"] == "no adapter"
        env.state.can.hub_factory = StubHub
        # end_lend: a bus that is gone, switched off, or runs already starts nothing more
        made = len(StubHub.made)
        env.run(can.end_lend("nope"))
        env.run(can.end_lend("b"))
        assert len(StubHub.made) == made and can.hub("b") is None
        env.run(can.end_lend("a"))
        assert can.hub("a") is not None
        env.run(can.end_lend("a"))
        assert len(StubHub.made) == made + 1
        # the error of a bus that is gone is forgotten with it
        env.state.can.hub_factory = Fails
        env.state.config.can_buses[0].bus.bitrate = 250000   # (a fresh start: it fails)
        env.apply()
        assert can.status("a")["state"] == "error"
        env.state.config.can_buses.pop(0)
        env.apply()
        assert "a" not in can._errors and can.status("a") is None
    finally:
        env.close()
    print("end_lend() starts nothing for a bus gone, off or running; a gone bus's error is "
          "forgotten  OK")


def test_services_after_a_lease():
    """The network services of a bus get its new hub when the lease is over, also when
    ser2netweb started while the adapter was lent out (no set of services yet)."""
    FakeServices.made, FakeServices.fail, FakeServices.keep = [], set(), True
    with Patched((can_services, "ServiceSet", FakeServices),
                 (can_services, "any_wanted", lambda b: True)):
        for lent_at_start in (False, True):
            env = Env({"can_buses": [bus("a", "lab")]})
            FakeServices.made = []
            try:
                can = env.state.can
                if lent_at_start:
                    can.lend.leases["a"] = object()
                env.apply()
                can.lend.leases["a"] = object()
                env.run(can.begin_lend("a"))
                assert can.hub("a") is None
                del can.lend.leases["a"]
                env.run(can.end_lend("a"))
                sset = can._services.get("a")
                assert can.hub("a") is not None and sset is not None, (lent_at_start, sset)
                assert sset.calls[-1] == "apply", (lent_at_start, sset.calls)
            finally:
                can.lend.leases.clear()
                env.close()
    print("a lease that ends gives the bus's network services the new hub  OK")


def test_lease_that_ended_before_it_began():
    env = Env({"can_buses": [bus("a", "lab")]})
    try:
        can = env.state.can
        env.apply()
        hub = can.hub("a")

        async def race():
            async with can._lock:            # (a change of the configuration under way)
                can.lend.leases["a"] = object()
                begin = asyncio.ensure_future(can.begin_lend("a"))
                await asyncio.sleep(0.02)
                del can.lend.leases["a"]     # (it switches lending off for the bus)
            try:
                await begin
            except LendError as e:
                return e.code
            return ""

        code = env.run(race())
        assert can.hub("a") is hub and code == "conflict", (can.hub("a"), code)
    finally:
        env.close()
    print("a lease ended by a change before its hub stopped: refused, the hub runs on  OK")


def test_slow_extras_end():
    """Extras that take longer than their share of a restart still end on their own."""
    ended = []

    class Slow(FakeExtras):
        async def stop(self) -> None:
            await asyncio.sleep(0.4)
            ended.append(self)

    FakeExtras.made, FakeExtras.fail = [], set()
    with Patched((can_extras, "BusExtras", Slow), (can_manager, "STOP_TIMEOUT_S", 0.3)):
        env = Env({"can_buses": [bus("a", "lab")]})
        try:
            env.state.can.hub_factory = SessionHub
            env.apply()
            assert env.run(env.state.can.restart("a")) == ""
            _until(env, lambda: ended == FakeExtras.made[:1], what="the old extras' end")
            _until(env, lambda: not env.state.can._ending, what="its task let go")
        finally:
            env.close()
    print("extras that take long to stop are left to finish, not cancelled half way  OK")


def test_locks_over_a_restart():
    """The locks of a bus hold over its restart, its stop and start; a job of the stopped
    run still releases its own; a bus that is deleted takes them with it."""
    from ser2netweb.can.hub import CanHub, HubError
    env = Env({"can_buses": [bus("a", "lab", adapter={"backend": "sim", "channel": "locks"},
                                 bus={"listen_only": False}, tx={"enabled": True})]})
    try:
        can = env.state.can
        can.hub_factory = CanHub
        env.apply()
        old = can.hub("a")
        old.lock_take("alice", ["tx", "config"], 600, "flashing")
        assert env.run(can.restart("a")) == ""
        hub = can.hub("a")
        assert hub is not old
        assert [(x.user, x.kinds, x.note) for x in hub.locks()] == \
            [("alice", ("tx", "config"), "flashing")], hub.locks()
        try:
            hub.lock_take("bob", ["tx"], 60)
            raise AssertionError("bob took alice's lock")
        except HubError as e:
            assert e.code == "locked"
        # (as a job's end after the bus restarted under it)
        assert old.lock_release("alice", ["config"]) == ["config"]
        assert [x.kinds for x in hub.locks()] == [("tx",)], hub.locks()
        for on in (False, True):
            env.state.config.can_buses[0].enabled = on
            env.apply()
        assert can.hub("a").lock_holder("tx") == "alice"
        kept = env.state.config.can_buses.pop()
        env.apply()
        env.state.config.can_buses.append(kept)
        env.apply()
        assert can.hub("a").locks() == []
    finally:
        env.close()
    print("the locks hold over a restart and a stop of the bus, and go with a deleted "
          "one  OK")


def test_folders_and_adapters():
    env = Env({"can_buses": [bus("a", "lab")]})
    try:
        can = env.state.can
        path = can.db_folder("a")
        assert os.path.isdir(path) and path == os.path.join(env.dir, "can", "a", "db")
        assert os.path.isfile(os.path.join(env.dir, "can", CAN_DIR_MARK))
        try:
            can.db_folder("../x")
        except ValueError:
            pass
        else:
            raise AssertionError("db_folder took a path")
        # python-can's module missing: its adapters are left out, the rest are listed
        saved = sys.modules.get("ser2netweb.can.pythoncan")
        sys.modules["ser2netweb.can.pythoncan"] = None
        try:
            found = can.adapters()
        finally:
            if saved is None:
                del sys.modules["ser2netweb.can.pythoncan"]
            else:
                sys.modules["ser2netweb.can.pythoncan"] = saved
        assert not [a for a in found if a["backend"] == "pythoncan"]
        assert found[-1]["backend"] == "sim"
    finally:
        env.close()
    # what a backend's list_adapters may give: a named tuple, a dataclass, a dict; else nothing
    Row = collections.namedtuple("Row", "channel name caps")

    @dataclasses.dataclass
    class Item:
        channel: str
        serial: str

    got = _adapter_entry("pythoncan", Row("0", "Leaf", ("fd", "identify")))
    assert got["channel"] == "0" and got["name"] == "Leaf" and got["caps"] == ["fd", "identify"]
    assert got["backend"] == "pythoncan" and got["available"] is True and got["usb_path"] == ""
    got = _adapter_entry("socketcan", Item("can0", "12345"))
    assert got["channel"] == "can0" and got["serial"] == "12345" and got["caps"] == []
    assert _adapter_entry("pythoncan", "can0") is None and _adapter_entry("x", None) is None
    print("db_folder() makes the folder and marks <data>/can; without the python-can module "
          "the others are listed; adapter entries from tuples and dataclasses  OK")


def main():
    test_extras_fail()
    test_hub_fails()
    test_watch()
    test_services_fail()
    test_lend_history_health_fail()
    test_logs_that_fail()
    test_starter_of_a_job()
    test_lend_end_and_leftovers()
    test_services_after_a_lease()
    test_lease_that_ended_before_it_began()
    test_slow_extras_end()
    test_locks_over_a_restart()
    test_folders_and_adapters()
    print("\nPASS: the CAN buses' manager when a part fails")


if __name__ == "__main__":
    main()
