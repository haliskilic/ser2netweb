"""The plumbing of CAN jobs (ser2netweb/can/jobs.py) and the bit-rate scan's steps
(bittiming.BitrateScan) on a stand-in hub (tests/_fake_canhub.py):

  * parameters from JSON: none, not an object, Optional / Union / other hints, params_dict;
  * a job's inbox (HubPort): a batch cut at its limit, the rest counted lost; frame times;
  * the life of a job: started twice, a bus that is not running, a run() that raises (an
    `internal` error with its text), a clean-up that raises, an audit writer and a traffic
    history that raise (logged, the job goes on), result();
  * the settings: the settings lock taken by somebody else in between, a lock the hub
    refuses, settings the hub refuses (the job ends with the hub's code), settings that
    can't be put back (restore_error in the result), a lock that can't be released, a bus
    with bus.manage off;
  * the registry: one job that changes the settings per bus, cancel of an unknown job,
    finished jobs pruned by age and by count;
  * the bit-rate scan: CAN FD data bit rates (the one with frames kept, its summary),
    error frames and events counted apart from frames, the rate with fewer errors chosen,
    a cancel during a step (settings put back, fewer steps), no valid frames anywhere; the
    rate found kept without the jump width, data timing and TDC values of the one before; a
    step that the adapter runs at another bit rate counts nothing.

Pure Python, no bus. Run: python3 tests/can/test_can_jobs.py
"""
import dataclasses
import json
import logging
import os
import sys
import threading
import time
from typing import Optional, Union

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import bittiming as bt
from ser2netweb.can import jobs
from ser2netweb.can.backend import BusSettings
from ser2netweb.can.errors import CAN_ERR_BUSERROR
from ser2netweb.can.frame import CAN_ERR_FLAG, F_TX, Frame
from ser2netweb.can.hub import HubError
from tests._fake_canhub import FakeHub

LOG = logging.getLogger("test_can_jobs")
WAIT = 30.0


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


class Scripted(jobs.Job):
    """A job whose run() is a function of the test."""
    kind = "scripted"
    transmits = False

    def __init__(self, hub, body=None, **kw):
        self.body = body
        super().__init__(hub, None, **kw)

    def run(self):
        if self.body is not None:
            self.body(self)


class Configuring(Scripted):
    kind = "configuring"
    configures = True


@dataclasses.dataclass
class Hinted:
    maybe: Optional[int] = None
    either: Union[int, str] = 0
    pair: tuple = ()
    names: list[str] = dataclasses.field(default_factory=list)
    table: dict = dataclasses.field(default_factory=dict)


def test_params():
    p = jobs.read_params(bt.ScanParams, None)
    assert p == bt.ScanParams(), p
    for bad in ([1, 2], "text", 5):
        try:
            jobs.read_params(bt.ScanParams, bad)
            raise AssertionError(f"accepted {bad!r}")
        except jobs.JobError as e:
            assert e.code == "bad-request" and "JSON object" in e.detail, e.detail
    h = jobs.read_params(Hinted, {"maybe": None, "either": "x", "pair": [1, 2],
                                  "names": ["a"], "table": {"k": 1}})
    assert (h.maybe, h.either, h.pair, h.names, h.table) == (None, "x", [1, 2], ["a"],
                                                              {"k": 1}), h
    assert jobs.read_params(Hinted, {"maybe": 7.0}).maybe == 7
    assert jobs.read_params(Hinted, {"either": 3}).either == 3
    for bad, text in (({"maybe": "7"}, "whole number"), ({"maybe": 7.5}, "whole number"),
                      ({"maybe": True}, "whole number"), ({"names": "a"}, "a list"),
                      ({"table": []}, "an object"), ({"nope": 1}, "Unknown parameters: nope")):
        try:
            jobs.read_params(Hinted, bad)
            raise AssertionError(f"accepted {bad}")
        except jobs.JobError as e:
            assert text in e.detail, (bad, e.detail)
    assert jobs.params_dict(None) == {} and jobs.params_dict(Hinted) == {}
    assert jobs.params_dict(Hinted(maybe=2))["maybe"] == 2
    print("parameters: none, not an object, Optional / Union / other hints, params_dict  OK")


def test_port_inbox_and_frame_time():
    hub = FakeHub()
    port = jobs.HubPort(hub, user="u", role="operator", max_frames=3)
    s = hub.sessions[0]
    frames = [hub.frame(0x100 + i, b"\x01") for i in range(5)]
    hub.deliver(s, *frames)
    assert port.lost == 2
    hub.deliver(s, hub.frame(0x200))
    assert port.lost == 3
    items = port.take(0)
    assert [f.can_id for f in items[0][1]] == [0x100, 0x101, 0x102], items
    hub.deliver(s, hub.frame(0x300))
    assert port.lost == 3 and [f.can_id for f in port.take(0)[0][1]] == [0x300]
    assert jobs.HubPort(hub, user="u", role="operator", max_frames=0).max_frames == 1
    f = Frame(1, 1000, 77, 0x1, 0, 0, b"", 0)
    assert jobs.frame_time(f, True) == 77 and jobs.frame_time(f, False) == 1000
    # a closed session wakes take() at once with the reason kept
    t0 = time.monotonic()
    hub.event(s, "closed", {"reason": "bus stopped"})
    assert port.take(5)[0][1] == "closed" and port.closed == "bus stopped"
    assert port.take(5) == [] and time.monotonic() - t0 < 2
    print("job inbox: a batch cut at its limit and the rest counted lost; frame times; "
          "a closed session  OK")


def test_life():
    hub = FakeHub()
    records = []
    job = Scripted(hub, user="ann", role="operator",
                   audit=lambda *a: records.append(a))
    job.start()
    try:
        job.start()
        raise AssertionError("started twice")
    except jobs.JobError as e:
        assert e.code == "bad-request" and "already" in e.detail, e.detail
    assert job.wait(WAIT) and job.state == "done" and job.result() == {}
    assert job.summary() == "" and job.status()["summary"] == ""
    assert [r[1] for r in records] == ["can_job_start", "can_job_end"], records

    hub.state = "stopped"
    try:
        Scripted(hub, user="ann", role="operator").start()
        raise AssertionError("the bus is not running")
    except jobs.JobError as e:
        assert e.code == "stopped", e.code
    hub.state = "running"

    def boom(job):
        job.result_data = {"partial": 1}
        raise RuntimeError("the adapter caught fire")

    job = Scripted(hub, boom, user="ann", role="operator")
    job.start()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "error" and st["error"] == {"code": "internal",
                                                      "detail": "the adapter caught fire"}, st
    assert job.result() == {"partial": 1}
    job = Scripted(hub, lambda j: (_ for _ in ()).throw(KeyError()), user="ann",
                   role="operator")
    job.start()
    assert job.wait(WAIT) and job.status()["error"]["detail"] == "KeyError", job.status()

    # an audit writer and a traffic history that raise: logged, the job goes on
    class BadHistory:
        def __init__(self):
            self.calls = []

        def event(self, what, *a, **kw):
            self.calls.append(what)
            raise OSError("disk full")

    hub.history = BadHistory()

    def audit(*a):
        raise OSError("audit log gone")

    job = Scripted(hub, lambda j: j.port(), user="ann", role="operator", audit=audit)
    job.start()
    assert job.wait(WAIT) and job.state == "done", job.status()
    assert hub.history.calls == ["scripted-start", "scripted-end"], hub.history.calls
    hub.history = None

    # a clean-up that raises (closing the job's session): logged, the job still ends
    class Brittle(FakeHub):
        def close_session(self, s):
            raise RuntimeError("hub gone")

    bhub = Brittle()
    job = Scripted(bhub, lambda j: j.port(), user="ann", role="operator")
    job.start()
    assert job.wait(WAIT) and job.state == "done" and job.ended > 0, job.status()
    print("job life: started twice, a stopped bus, run() raising (internal, its text), "
          "audit / history / clean-up raising are logged  OK")


def test_revoked():
    hub = FakeHub()
    job = Scripted(hub, lambda j: j.sleep(30), user="ann", role="operator")
    job.start()
    job.revoke("ann may not transmit any more.")
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "error" and st["error"] == {
        "code": "not-allowed", "detail": "ann may not transmit any more."}, st
    print("a job revoked ends with the reason  OK")


def test_settings_lock_and_restore():
    hub = FakeHub()
    hub.lock = "bob"
    job = Configuring(hub, user="adm", role="admin")
    try:
        job.hold_config(10)
        raise AssertionError("bob holds the lock")
    except jobs.JobError as e:
        assert e.code == "locked" and "bob" in e.detail, e.detail
    hub.lock = None
    hub.lock_error = HubError("not-permitted", "the lock is not yours to take")
    job = bt.BitrateScan(hub, {"bitrates": [500_000], "dwell_ms": 50, "settle_ms": 0},
                         user="adm", role="admin")
    try:
        job.start()
        raise AssertionError("the hub refused the lock")
    except jobs.JobError as e:
        assert (e.code, e.detail) == ("not-permitted", "the lock is not yours to take"), e
    assert hub.sessions == [] and hub.lock is None and job.state == "starting"
    hub.lock_error = None

    # settings the hub refuses: the job ends with the hub's code
    hub.settings_error = HubError("not-supported", "no such bit rate here")
    job = bt.BitrateScan(hub, {"bitrates": [500_000], "dwell_ms": 50, "settle_ms": 0},
                         user="adm", role="admin")
    job.start()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "error" and st["error"] == {"code": "not-supported",
                                                      "detail": "no such bit rate here"}, st
    assert hub.lock is None
    hub.settings_error = None

    # settings that can't be put back: restore_error; a lock that can't be released
    def result(settings):
        if len(hub.settings_log) > 1:      # the scan's step went through, putting back not
            raise RuntimeError("the adapter is gone")
        return {"ok": True}

    hub.settings_result = result
    hub.release_error = RuntimeError("lock table broken")
    job = bt.BitrateScan(hub, {"bitrates": [500_000], "dwell_ms": 50, "settle_ms": 0},
                         user="adm", role="admin")
    job.start()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "done" and st["result"]["restore_error"] == "the adapter is gone", st
    assert len(hub.settings_log) == 2 and hub.settings_log[1] == BusSettings(bitrate=500_000)
    assert hub.settings_log[0].listen_only and not hub.settings_log[0].loopback
    assert "could not be put back: the adapter is gone" in st["summary"], st["summary"]
    # ... also when the hub answers so instead of raising (the adapter refused)
    hub.release_error = hub.lock = None
    hub.settings_log.clear()
    hub.settings_result = lambda s: {"ok": len(hub.settings_log) < 2, "warning": "no answer"}
    job = bt.BitrateScan(hub, {"bitrates": [500_000], "dwell_ms": 50, "settle_ms": 0},
                         user="adm", role="admin")
    job.start()
    assert job.wait(WAIT)
    assert job.status()["result"]["restore_error"] == "no answer", job.status()
    hub.settings_result = None
    hub.lock = None

    # bus.manage off: nobody may configure
    unmanaged = FakeHub(bus={"manage": False})
    try:
        jobs.may_configure(unmanaged, "adm", "admin")
        raise AssertionError("bus.manage is off")
    except jobs.JobError as e:
        assert e.code == "not-managed", e.code
    print("settings: the lock taken in between, refused by the hub, settings refused, "
          "not put back (restore_error), lock release failing, bus.manage off  OK")


def test_registry():
    hub = FakeHub()
    hold = threading.Event()
    reg = jobs.JobRegistry(per_bus=4, keep=2, keep_s=3600)
    first = reg.add(Configuring(hub, lambda j: hold.wait(WAIT), user="a", role="admin"))
    try:
        reg.add(Configuring(hub, user="b", role="admin"))
        raise AssertionError("two jobs that change the settings")
    except jobs.JobError as e:
        assert e.code == "busy" and "settings" in e.detail, e.detail
    other = FakeHub()
    reg.add(Configuring(other, user="b", role="admin")).wait(WAIT)   # another bus: fine
    assert reg.cancel("t-none", "a", "admin") is False
    try:
        reg.cancel(first.id, "b", "operator")
        raise AssertionError("cancelled another user's job")
    except jobs.JobError as e:
        assert e.code == "not-allowed", e.code
    hold.set()
    assert first.wait(WAIT)
    # pruned: beyond `keep` finished jobs, the oldest go; and those older than keep_s
    done = [reg.add(Scripted(hub, user="a", role="operator")) for _i in range(3)]
    for j in done:
        assert j.wait(WAIT)
    left = {j.id for j in reg.jobs()}
    assert len(left) == 2 and done[-1].id in left and first.id not in left, left
    reg.keep_s = 0.0
    for j in reg.jobs():
        j.ended -= 1.0
    assert reg.jobs() == [] and reg.status() == []
    print("registry: one settings job per bus, cancel of an unknown or another's job, "
          "finished jobs pruned by count and age  OK")


class Feeder:
    """Frames on the stand-in bus while the scan listens: `plan(settings)` says what the
    current settings bring ([(kind, ...)]); delivered every few ms to the scan's port."""

    def __init__(self, hub, plan):
        self.hub, self.plan = hub, plan
        self.stop = threading.Event()
        # a settings change waits for a delivery under way, so no frame of the settings
        # before lands after the scan's step began (it empties the inbox first)
        self.lock = threading.Lock()
        hub.settings_result = self._switch
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _switch(self, settings):
        with self.lock:
            return {"ok": True}

    def _run(self):
        while not self.stop.wait(0.003):
            with self.lock:
                self._deliver()

    def _deliver(self):
        ports = [s for s in self.hub.sessions if s.sink is not None]
        if ports and self.hub.settings_log:
            for what in self.plan(self.hub.settings_log[-1]):
                if what == "frame":
                    self.hub.reply(ports[0], 0x123, b"\x01\x02")
                elif what == "own":
                    self.hub.deliver(ports[0], self.hub.frame(0x124, b"\x01", flags=F_TX))
                elif what == "error":
                    self.hub.reply(ports[0], CAN_ERR_FLAG | CAN_ERR_BUSERROR, bytes(8))
                elif what == "event":
                    self.hub.event(ports[0], "state", {"state": "error-warning"})

    def close(self):
        self.stop.set()
        self.thread.join(5)


def test_scan_fd_errors_and_cancel():
    wanted = {"bitrate": 500_000, "fd": True, "data_bitrate": 1_000_000, "listen_only": False}
    hub = FakeHub(wanted=wanted)

    def plan(s):
        if s.bitrate == 500_000 and s.data_bitrate == 2_000_000:
            return ["frame", "own", "event"]
        return ["error", "event"]

    feed = Feeder(hub, plan)
    try:
        job = bt.BitrateScan(hub, {"bitrates": [500_000], "fd": True,
                                   "data_bitrates": [1_000_000, 2_000_000, 4_000_000],
                                   "dwell_ms": 120, "settle_ms": 0, "keep_found": True},
                             user="adm", role="admin")
        job.start()
        assert job.wait(WAIT)
        st = job.status()
        json.dumps(st)
        r = st["result"]
        assert st["state"] == "done", st
        assert [(s["data_bitrate"], s["frames"] > 0, s["errors"] > 0) for s in r["steps"]] == [
            (1_000_000, False, True), (2_000_000, True, False), (4_000_000, False, True)], r
        assert r["steps"][1]["ids"] == ["123"] and r["steps"][1]["id_count"] == 1, r["steps"][1]
        assert r["best"] == {"bitrate": 500_000, "data_bitrate": 2_000_000,
                             "frames": r["best"]["frames"]}, r["best"]
        assert r["kept"]["data_bitrate"] == 2_000_000
        assert "data phase 2000000" in st["summary"], st["summary"]
        last = hub.settings_log[-1]
        assert (last.bitrate, last.fd, last.data_bitrate, last.listen_only) == (
            500_000, True, 2_000_000, False), last
        assert all(s.listen_only and s.fd for s in hub.settings_log[:-1]), hub.settings_log
    finally:
        feed.close()

    # two rates with frames: the one with fewer error frames is the best
    hub = FakeHub()
    feed = Feeder(hub, lambda s: {250_000: ["frame", "error"], 125_000: ["frame"]}.get(
        s.bitrate, []))
    try:
        job = bt.BitrateScan(hub, {"bitrates": [250_000, 125_000, 50_000], "dwell_ms": 100,
                                   "settle_ms": 0, "keep_found": True},
                             user="adm", role="admin")
        job.start()
        assert job.wait(WAIT)
        r = job.status()["result"]
        assert [len(r["found"]), r["best"]["bitrate"]] == [2, 125_000], r
        assert "kept" not in r and hub.settings_log[-1].bitrate == 500_000, r
    finally:
        feed.close()

    # nothing anywhere: the summary says how many were tried
    hub = FakeHub()
    job = bt.BitrateScan(hub, {"bitrates": [250_000, 125_000], "dwell_ms": 50,
                               "settle_ms": 0}, user="adm", role="admin")
    job.start()
    assert job.wait(WAIT)
    st = job.status()
    assert st["result"]["best"] is None and "any of the 2 bit rates" in st["summary"], st

    # a cancel during the first step: fewer steps, the settings put back, `cancelled`
    hub = FakeHub()
    job = bt.BitrateScan(hub, {"bitrates": [250_000, 125_000, 50_000], "dwell_ms": 60_000,
                               "settle_ms": 0}, user="adm", role="admin")
    assert job.summary() == ""
    job.start()
    assert _wait(lambda: len(hub.settings_log) >= 1)
    job.cancel()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "cancelled" and len(st["result"]["steps"]) <= 1, st
    assert hub.settings_log[-1] == BusSettings(bitrate=500_000), hub.settings_log[-1]
    assert hub.lock is None
    print("bit-rate scan: CAN FD data rates (the one found kept), error frames and events "
          "apart, the rate with fewer errors, nothing found, a cancel mid-step  OK")


def test_scan_keeps_only_the_rate():
    """The bit rate found is kept as the scan ran it: the jump width (and with a data bit rate
    found, the data phase's timing and TDC values) set for the rate before don't go with it."""
    wanted = {"bitrate": 125_000, "sample_point": 0.75, "sjw": 4, "listen_only": False,
              "restart_ms": 250, "fd": True, "data_bitrate": 1_000_000,
              "data_sample_point": 0.8, "data_sjw": 8, "data_tq": 25, "data_prop_seg": 11,
              "data_phase_seg1": 20, "data_phase_seg2": 8, "tdc_mode": "auto", "tdco": 64}

    def scan(**params):
        hub = FakeHub(wanted=dict(wanted))
        feed = Feeder(hub, lambda s: ["frame"] if s.bitrate == 500_000 and (
            not s.fd or s.data_bitrate in params.get("data_bitrates", [])) else [])
        try:
            job = bt.BitrateScan(hub, {"dwell_ms": 100, "settle_ms": 0, "keep_found": True,
                                       **params}, user="adm", role="admin")
            job.start()
            assert job.wait(WAIT)
            assert job.status()["result"].get("kept"), job.status()
        finally:
            feed.close()
        return hub.settings_log[-1]

    s = scan(bitrates=[250_000, 500_000])
    assert (s.bitrate, s.sample_point, s.sjw) == (500_000, 0.0, 0), s
    # (the data phase was not scanned: the bus's own stays, as the other settings)
    assert (s.fd, s.data_bitrate, s.data_sjw, s.data_tq, s.tdco) == (True, 1_000_000, 8, 25, 64), s
    assert not s.listen_only and s.restart_ms == 250, s
    s = scan(bitrates=[500_000], fd=True, data_bitrates=[5_000_000])
    assert (s.bitrate, s.sjw, s.fd, s.data_bitrate) == (500_000, 0, True, 5_000_000), s
    assert (s.data_sample_point, s.data_sjw, s.data_tq, s.data_prop_seg, s.data_phase_seg1,
            s.data_phase_seg2) == (0.0, 0, 0, 0, 0, 0), s
    assert (s.tdc_mode, s.tdco) == ("", 0), "tdco 64 was for 1 Mbit/s"
    s = scan(bitrates=[500_000], fd=True, data_bitrates=[1_000_000])
    assert (s.data_bitrate, s.tdc_mode, s.tdco) == (1_000_000, "auto", 64), s
    print("bit-rate scan: the rate found is kept without the jump width, data timing and TDC "
          "values of the rate before  OK")


def test_scan_adapter_runs_another_rate():
    """A step counts when the adapter runs its bit rate as near as its clock gives it, not
    when it says it runs another one (refused by nobody)."""
    hub = FakeHub()
    feed = Feeder(hub, lambda s: ["frame"])
    runs = {62_000: 62_500, 125_000: 500_000}

    def switch(settings):
        with feed.lock:
            return {"ok": True, "differs": True, "warning": "",
                    "actual": {"bitrate": runs.get(settings.bitrate, settings.bitrate)}}

    hub.settings_result = switch
    try:
        job = bt.BitrateScan(hub, {"bitrates": [125_000, 62_000], "dwell_ms": 100,
                                   "settle_ms": 0}, user="adm", role="admin")
        job.start()
        assert job.wait(WAIT)
    finally:
        feed.close()
    r = job.status()["result"]
    assert [(s["applied"], s["frames"] > 0) for s in r["steps"]] == [
        (False, False), (True, True)], r["steps"]
    assert r["steps"][0]["warning"] == "the adapter runs 500000 bit/s, not 125000", r["steps"][0]
    assert r["best"]["bitrate"] == 62_000 and len(r["found"]) == 1, r["found"]
    print("bit-rate scan: a step the adapter runs at another bit rate counts nothing, one "
          "within 1 % does  OK")


def main():
    logging.basicConfig(level=logging.CRITICAL)
    test_params()
    test_port_inbox_and_frame_time()
    test_life()
    test_revoked()
    test_settings_lock_and_restore()
    test_registry()
    test_scan_fd_errors_and_cancel()
    test_scan_keeps_only_the_rate()
    test_scan_adapter_runs_another_rate()
    print("\nPASS: CAN jobs")


if __name__ == "__main__":
    main()
