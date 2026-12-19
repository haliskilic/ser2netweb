"""The CAN hub (ser2netweb/can/hub.py) when things fail: adapters whose calls raise, sinks
and audit callbacks that break, limits, and the pure helpers behind the status.

Checked: a LoopSink ignores an empty batch, keeps an ordinary event in front of the frames
it drops (the `lost` item first), and is not hurt by a closed event loop; a CollectSink's
wait() gives up at its timeout; a statistics roll at the instant of its mark changes
nothing; settings_differ() compares the CAN FD data bit rate and the sample points with
their tolerance and the jump widths exactly, _short() says "unknown" for no settings;
start() twice starts one set of threads; flush() with an adapter whose flush fails drops
the queued frames and says the adapter's queue stays (result and audit); bus_restart() and
identify() map the adapter's NotPermitted / NotSupported / BackendError / OSError to
not-permitted / not-supported / failed, refuse a viewer and a closed adapter; somebody
else's periodic frame is not removed by an operator (an admin may); lock_release() takes
one kind as a string; settings_set() refuses while the adapter is not open; an adapter
whose open() raises a BackendError or a bug is looked for again (the bug logged once with
its traceback), one whose recv() raises a bug is opened again (logged), one that fails
after it stayed open is a plain warning, one whose close() raises is closed quietly; a
bus-off adapter pauses transmission at once; a link that can't be read and counters that
can't be true in the reported state are not shown; a running interface that is down says
so; the per-identifier table stops at IDS_MAX (counted); a session without a sink gets no
events but its frames are sent; an unreadable allow-list allows nothing; the bus's own
periodic frames that are no frame or have no valid period are skipped with a warning; an
audit callback and a statistics roll that raise are logged, the hub goes on; a transmit
lock that runs out is announced as expired.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_hub_faults.py
"""
import asyncio
import dataclasses
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import hub as hub_mod
from ser2netweb.can.backend import BackendError, BusSettings, NotPermitted, NotSupported
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import CAN_ERR_FLAG, F_FD, Frame, TxRequest
from ser2netweb.can.hub import CanHub, CollectSink, HubError, LoopSink
from ser2netweb.can.sim import SimBackend, SimBus, SimNode

RATE = 125000


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def text(self, level=logging.DEBUG):
        return [r.getMessage() for r in list(self.records) if r.levelno >= level]

    def tracebacks(self):
        return [r.getMessage() for r in list(self.records) if r.exc_info]


def _logger(name):
    log = logging.getLogger(f"test_can_hub_faults.{name}")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    records = _Records()
    log.handlers = [records]
    return log, records


def _cfg(name, bus=None, tx=None, **extra):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": False, **(bus or {})},
         "tx": {"enabled": True, **(tx or {})}, **extra}
    return CanBusConfig.from_dict(d)


def _hub(name, *, factory=None, audit=None, start=True, log=None, cfg=None, **kw):
    if log is None:
        log, _records = _logger(name)
    hub = CanHub(cfg or _cfg(name, **kw), log=log, backend_factory=factory, audit=audit)
    hub.reopen_s = 0.1
    if start:
        hub.start()
        assert _wait(lambda: hub.state == "running", 5), hub.snapshot()
    return hub


def _done(hub, name):
    hub.stop()
    SimBus.discard(name)


def _req(can_id, data=b"", ref=0, flags=0):
    return TxRequest(ref, can_id, flags, len(data), data, 0, 0)


def _refused(fn, code):
    try:
        fn()
    except HubError as e:
        assert e.code == code, (code, e.code, e.detail)
        return e.detail
    raise AssertionError(f"not refused ({code})")


def _frame(seq, can_id=0x100):
    return Frame(seq, seq, 0, can_id, 0, 1, bytes([seq & 0xFF]), 0)


# ------------------------------------------------------------------ pure parts
def test_sinks():
    loop = asyncio.new_event_loop()
    try:
        sink = LoopSink(loop, maxlen=2)
        sink.frames([])
        assert sink.pending() == 0 and sink.get_nowait() is None, "an empty batch: nothing"
        sink.event("state", {"state": "running"})
        sink.frames([_frame(1), _frame(2), _frame(3)])
        items = [sink.get_nowait() for _ in range(3)]
        assert items[0] == ("event", "lost", {"count": 1}), items
        assert items[1] == ("event", "state", {"state": "running"}), "the event is kept"
        assert items[2][0] == "frames" and [f.seq for f in items[2][1]] == [2, 3], items
        assert sink.get_nowait() is None and sink.lost == 1 and sink.lost_events == 0
    finally:
        loop.close()
    # the loop is closed: the hub's thread goes on filling, nobody is woken
    sink.frames([_frame(4)])
    sink.event("state", {})
    assert sink.pending() == 1
    late = LoopSink(loop)
    late.frames([_frame(5)])
    assert late.get_nowait()[1][0].seq == 5
    collect = CollectSink()
    t0 = time.monotonic()
    assert not collect.wait(lambda k: bool(k.batches), 0.1)
    assert time.monotonic() - t0 < 2.0
    print("sinks: an empty batch ignored, an event ahead of dropped frames kept, a closed "
          "loop, CollectSink.wait() times out  OK")


def test_pure_helpers():
    st = hub_mod._Stats()
    st.rx, st.tx, st.errors = 50, 5, 1
    st._mark = (time.monotonic() + 3600, 0, 0, 0, 0, 0)   # (a mark not yet reached)
    st.roll(RATE, 0)
    assert (st.rx_fps, st.tx_fps, st.err_fps, st.load_percent) == (0.0, 0.0, 0.0, 0.0)
    st._mark = (time.monotonic() - 1.0, 0, 0, 0, 0, 0)
    st.bits_nominal, st.bits_data = RATE // 2, 1_000_000
    st.roll(RATE, 2_000_000)
    assert 40 < st.rx_fps <= 50 and 0 < st.load_percent <= 100, vars(st)

    base = BusSettings(bitrate=500000, fd=True, data_bitrate=2000000, sample_point=0.875,
                       sjw=1, data_sample_point=0.75, data_sjw=1, listen_only=False)
    same = dataclasses.replace(base)
    assert not hub_mod.settings_differ(base, same)
    assert not hub_mod.settings_differ(base, None), "an adapter that tells nothing"
    cases = {"data bit rate": dict(data_bitrate=4000000),
             "sample point": dict(sample_point=0.8),
             "jump width": dict(sjw=2),
             "data sample point": dict(data_sample_point=0.8),
             "data jump width": dict(data_sjw=3)}
    for what, change in cases.items():
        assert hub_mod.settings_differ(base, dataclasses.replace(base, **change)), what
    # within the tolerance, or left to the adapter (0), is the same
    assert not hub_mod.settings_differ(base, dataclasses.replace(base, sample_point=0.88))
    assert not hub_mod.settings_differ(dataclasses.replace(base, sample_point=0.0),
                                       dataclasses.replace(base, sample_point=0.6))
    classic = dataclasses.replace(base, fd=False)
    assert not hub_mod.settings_differ(classic, dataclasses.replace(
        classic, data_bitrate=1, data_sample_point=0.5, data_sjw=9)), \
        "a classic bus: the data phase is not compared"
    assert hub_mod._short(None) == "unknown"
    text = hub_mod._short(dataclasses.replace(base, fd_non_iso=True, tdc_mode="auto",
                                              one_shot=True, restart_ms=0))
    assert text == ("500000 bit/s, CAN FD 2000000 bit/s non-ISO, TDC auto, one-shot, "
                    "restart 0 ms"), text
    print("helpers: a roll before its mark changes nothing; settings_differ() for the data "
          "phase, sample points (tolerance) and jump widths; _short()  OK")


# ------------------------------------------------------------------ calls that fail
class _Faulty(SimBackend):
    """A simulated adapter whose calls fail as `mode` says."""
    mode = {}

    def link_info(self):
        info = super().link_info()
        state = _Faulty.mode.get("state")
        if state:
            info = dataclasses.replace(info, state=state)
        if _Faulty.mode.get("down"):
            info = dataclasses.replace(info, up=False)
        if _Faulty.mode.get("counters"):
            info = dataclasses.replace(info, tec=_Faulty.mode["counters"][0],
                                       rec=_Faulty.mode["counters"][1])
        if _Faulty.mode.get("caps") is not None:
            info = dataclasses.replace(info, settings=None, caps=_Faulty.mode["caps"])
        if _Faulty.mode.get("link_raises"):
            raise OSError("netlink said no")
        return info

    def apply(self, settings):
        self._fail("apply")
        super().apply(settings)

    def _fail(self, what):
        e = _Faulty.mode.get(what)
        if e is not None:
            raise e

    def flush_tx(self):
        self._fail("flush")
        super().flush_tx()

    def restart(self):
        self._fail("restart")
        super().restart()

    def identify(self, seconds):
        self._fail("identify")


def test_calls_that_fail():
    name = "hubf-calls"
    _Faulty.mode = {}
    audits = []
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name, factory=lambda b: _Faulty(b), audit=lambda *a: audits.append(a))
    hub.start()   # a second start(): the threads run already
    assert len([t for t in threading.enumerate() if t.name == f"can-rx-{hub.bus.label()}"]) == 1
    op = hub.open_session("api", "ann", "operator", "10.0.0.1:1", True, CollectSink())
    viewer = hub.open_session("api", "vic", "viewer", "", False, CollectSink())
    # flush: the adapter's flush fails; the queued frames still go
    _Faulty.mode = {"flush": BackendError("the adapter's queue is stuck")}
    result = hub.flush(op)
    assert result["ok"] is False and result["error"] == "the adapter's queue is stuck", result
    assert any(a[1] == "can_flush" and "the adapter's queue stays: the adapter's queue is stuck"
               in a[2] for a in audits), audits
    _Faulty.mode = {"flush": OSError()}
    assert hub.flush(op)["error"] == "OSError", "no text: the exception's name"
    # bus restart: the roles, not in bus-off, then the adapter's refusals
    _Faulty.mode = {}
    _refused(lambda: hub.bus_restart(viewer), "not-allowed")
    assert "nothing to restart" in _refused(lambda: hub.bus_restart(op), "not-bus-off")
    for error, code in ((NotPermitted("needs the helper"), "not-permitted"),
                        (NotSupported("no restart here"), "not-supported"),
                        (BackendError("netlink failed"), "failed"),
                        (OSError("EIO"), "failed")):
        _Faulty.mode = {"state": "bus-off", "restart": error}
        assert _wait(lambda: hub._link.state == "bus-off", 3)
        assert str(error) in _refused(lambda: hub.bus_restart(op), code)
    assert not any(a[1] == "can_busrestart" for a in audits), "nothing restarted: no record"
    # identify: the adapter's refusals
    for error, code, text in ((NotSupported("no LED"), "not-supported", "no LED"),
                              (BackendError("USB stall"), "failed", "USB stall"),
                              (OSError(), "failed", "OSError")):
        _Faulty.mode = {"identify": error}
        assert _refused(lambda: hub.identify(op, 3), code) == text
    assert not any(a[1] == "can_identify" for a in audits)
    # settings the adapter fails to take: a warning, the adapter as it was
    admin = hub.open_session("api", "root", "admin", "", True, CollectSink())
    _Faulty.mode = {"apply": BackendError("netlink refused")}
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=False,
                                                 berr_reporting=False, one_shot=True))
    assert not result["ok"] and result["warning"] == "setting the adapter up failed: netlink " \
        "refused", result
    assert hub.snapshot()["settings"]["warning"] == result["warning"]
    # periodic frames: another operator may not end one, an admin may
    _Faulty.mode = {}
    assert _wait(lambda: "bus-off" not in hub.sched.snapshot()["paused"], 3)
    job = hub.periodic_add(op, _req(0x321, b"\x01"), 20_000_000)
    assert peer.wait(lambda p: any(f.can_id == 0x321 for f in p.frames()), 3)
    other = hub.open_session("api", "bob", "operator", "", True, CollectSink())
    assert "another session" in _refused(lambda: hub.periodic_remove(other, job), "not-allowed")
    assert [j["id"] for j in hub.periodic_list()] == [job], "still there"
    assert hub.periodic_remove(admin, job) and not hub.periodic_list()
    # a lock released by one kind given as a string
    hub.lock_take("ann", ("tx", "config"), 60)
    assert hub.lock_release("ann", "config") == ["config"]
    assert hub.lock_holder("tx") == "ann" and hub.lock_holder("config") is None
    assert hub.lock_release("ann", "tx") == ["tx"]
    hub.stop()
    # the adapter is closed now
    _refused(lambda: hub.bus_restart(op), "stopped")
    _refused(lambda: hub.identify(op, 3), "stopped")
    _refused(lambda: hub.settings_set(admin, BusSettings(bitrate=RATE)), "stopped")
    SimBus.discard(name)
    print("calls that fail: flush (the adapter's queue stays), settings it fails to take, "
          "bus restart and identify map the adapter's refusals, another session's periodic frame, a lock kind as a string, "
          "a closed adapter refused  OK")


def test_link_that_lies():
    name = "hubf-link"
    log, records = _logger("link")
    _Faulty.mode = {"counters": (0, 0), "state": "error-passive"}
    hub = _hub(name, factory=lambda b: _Faulty(b), log=log)
    snap = hub.snapshot()
    assert snap["link"]["state"] == "error-passive" and snap["link"]["tec"] is None \
        and snap["link"]["rec"] is None, "0 / 0 can't be error passive: not shown"
    _Faulty.mode = {"down": True}
    assert _wait(lambda: hub.snapshot()["error"] == f"The interface {name} is down.", 3), \
        hub.snapshot()["error"]
    assert hub.state == "running"
    # a link that can't be read: the last one stays
    _Faulty.mode = {"link_raises": True}
    assert _wait(lambda: sum("link info failed: netlink said no" in m
                             for m in records.text()) >= 2, 5), "two status steps read nothing"
    assert hub.snapshot()["link"]["state"] == "error-active" and hub.state == "running"
    _done(hub, name)
    # a bus-off adapter at once: transmission waits
    name = "hubf-busoff"
    _Faulty.mode = {"state": "bus-off", "counters": (255, 0)}
    hub = _hub(name, factory=lambda b: _Faulty(b))
    assert "bus-off" in hub.sched.snapshot()["paused"], hub.sched.snapshot()
    _Faulty.mode = {}
    _done(hub, name)
    # an adapter that tells its capabilities but not its settings, without CAN FD: a CAN FD
    # frame is refused though the bus wants CAN FD
    name = "hubf-nofd"
    SimNode(name, "peer", RATE, fd=True, data_bitrate=1000000)
    _Faulty.mode = {"caps": frozenset({"listen-only", "one-shot"})}
    hub = _hub(name, factory=lambda b: _Faulty(b), bus={"fd": True, "data_bitrate": 1000000})
    s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
    assert _wait(lambda: hub.snapshot()["adapter"]["caps"] == ["listen-only", "one-shot"], 3)
    assert hub.submit(s, [_req(0x10, bytes(12), flags=F_FD)]) == ["fd-on-classic-bus"]
    assert hub.submit(s, [_req(0x10, b"\x01")]) == ["queued"]
    _Faulty.mode = {}
    _done(hub, name)
    print("the link: counters that can't be true not shown, an interface that is down said, a "
          "link that can't be read keeps the last one, bus-off at open pauses sending  OK")


class _OpenFails(SimBackend):
    errors = []

    def open(self):
        if _OpenFails.errors:
            raise _OpenFails.errors.pop(0)
        super().open()


class _RecvFails(SimBackend):
    errors = []
    closes = 0

    def recv(self, timeout):
        if _RecvFails.errors and _RecvFails.errors[0][0] <= time.monotonic():
            raise _RecvFails.errors.pop(0)[1]
        return super().recv(min(timeout, 0.05))

    def close(self):
        _RecvFails.closes += 1
        super().close()
        if _RecvFails.closes == 1:
            raise OSError("close failed")


def test_reader_failures():
    name = "hubf-open"
    log, records = _logger("open")
    _OpenFails.errors = [BackendError("the driver refused"), RuntimeError("a bug"),
                         RuntimeError("a bug"), BackendError("")]
    hub = _hub(name, factory=lambda b: _OpenFails(b), log=log, start=False)
    hub.start()
    assert _wait(lambda: hub.state == "running" and not _OpenFails.errors, 5), hub.snapshot()
    warnings = records.text(logging.WARNING)
    assert any("the driver refused (looking for it every 0.1 s)" in w for w in warnings), \
        warnings
    bugs = [m for m in records.tracebacks() if "opening the adapter failed" in m]
    assert len(bugs) == 1, f"the same bug twice: one traceback ({bugs})"
    _done(hub, name)

    name = "hubf-recv"
    log, records = _logger("recv")
    _RecvFails.closes = 0
    soon = time.monotonic() + 0.1
    _RecvFails.errors = [(soon, ValueError("a bug in the reader"))]
    hub = _hub(name, factory=lambda b: _RecvFails(b), log=log, start=False)
    hub.start()
    assert _wait(lambda: not _RecvFails.errors and hub.state == "running", 5), hub.snapshot()
    assert any("reading the adapter failed" in m for m in records.tracebacks()), records.text()
    assert any("closing the adapter failed" in m for m in records.text()), \
        "a close that raises: debug only"
    # after it stayed open: a plain warning, the state says it, then open again
    later = time.monotonic() + hub_mod.QUICK_FAIL_S + 0.3
    _RecvFails.errors = [(later, BackendError("the adapter went away"))]
    assert _wait(lambda: not _RecvFails.errors, 5)
    assert _wait(lambda: "CAN bus hubf-recv: the adapter went away" in records.text(
        logging.WARNING), 3), records.text(logging.WARNING)
    assert _wait(lambda: hub.state == "running", 3)
    assert not [m for m in records.tracebacks() if "went away" in m], "a BackendError: no trace"
    _done(hub, name)
    print("the reader: open() failing (backend error, a bug once with its traceback), recv() "
          "with a bug, a late failure as a warning, a close() that raises  OK")


def test_limits_and_odd_sessions():
    name = "hubf-limits"
    peer = SimNode(name, "peer", RATE)
    saved = hub_mod.IDS_MAX
    hub_mod.IDS_MAX = 4
    try:
        hub = _hub(name)
        watch = CollectSink()
        hub.open_session("web", "w", "viewer", "", False, watch)
        for i in range(7):
            peer.send(0x200 + i, b"\x01")
        assert watch.wait(lambda k: len(k.all_frames()) == 7, 5)
        snap = hub.snapshot()
        assert snap["totals"]["ids_overflow"] == 3 and len(hub.ids()) == 4, snap["totals"]
        assert snap["totals"]["rx"] == 7, "every frame counted, the table full"
    finally:
        hub_mod.IDS_MAX = saved
    # a session without a sink: its frames go, it gets nothing
    blind = hub.open_session("api", "robot", "operator", "", True, None)
    assert hub.submit(blind, [_req(0x55, b"\x55")]) == ["queued"]
    assert peer.wait(lambda p: any(f.can_id == 0x55 for f in p.frames()), 3)
    assert _wait(lambda: blind.tx_ok == 1, 3)
    # a session without filters that does not want error frames: data frames still come
    quiet = CollectSink()
    s = hub.open_session("web", "q", "viewer", "", False, quiet, want_errors=False)
    from ser2netweb.can.backend import RawRx
    from ser2netweb.can.errframe import error_frame
    err_id, err_data = error_frame(0x08)
    hub._handle([RawRx(1, 0, err_id, 0, len(err_data), err_data, False, 0),
                 RawRx(2, 0, 0x77, 0, 1, b"\x07", False, 0)])
    assert quiet.wait(lambda k: bool(k.all_frames()), 3)
    got = quiet.all_frames()
    assert [f.can_id for f in got] == [0x77], got
    assert any(f.can_id & CAN_ERR_FLAG for f in watch.all_frames()), "others get the error"
    hub.close_session(s)
    _done(hub, name)
    print("limits: the identifier table stops at IDS_MAX (counted), a session without a sink, "
          "data frames for a session that wants no error frames  OK")


def test_policy_odds():
    name = "hubf-policy"
    peer = SimNode(name, "peer", RATE)
    cfg = _cfg(name, tx={"periodic": [
        {"id": "good", "can_id": "123", "data": "01", "period_ms": 20},
        {"id": "badid", "can_id": "zz", "data": "01", "period_ms": 20},
        {"id": "toolong", "can_id": "124", "data": "00" * 9, "period_ms": 20},
        {"id": "fast", "can_id": "125", "data": "01", "period_ms": 0.001},
        {"id": "off", "can_id": "126", "data": "01", "period_ms": 20, "enabled": False}]})
    log, records = _logger("policy")
    hub = _hub(name, cfg=cfg, log=log)
    assert peer.wait(lambda p: any(f.can_id == 0x123 for f in p.frames()), 3)
    warnings = records.text(logging.WARNING)
    assert any("periodic frame badid is not a valid frame; skipped" in w for w in warnings), \
        warnings
    assert any("periodic frame toolong can't be sent; skipped" in w for w in warnings)
    assert any("periodic frame fast can't be sent; skipped" in w for w in warnings)
    assert not any(" off " in w for w in warnings)
    assert {j["id"] for j in hub.periodic_list()} == {"good"}, hub.periodic_list()
    _done(hub, name)

    # an allow-list this release can't read: nothing may be sent (rather than everything)
    name = "hubf-allow"
    SimNode(name, "peer", RATE)
    cfg = _cfg(name)
    cfg.tx.allow_ids = "100-zz"
    hub = _hub(name, cfg=cfg)
    s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
    assert hub.submit(s, [_req(0x100), _req(0x7FF)]) == ["id-not-allowed"] * 2
    _done(hub, name)
    print("policy: the bus's periodic frames that are no frame / too long / too fast skipped "
          "with a warning, an unreadable allow-list allows nothing  OK")


def test_callbacks_that_raise():
    name = "hubf-audit"
    SimNode(name, "peer", RATE)
    log, records = _logger("audit")

    def audit(*_a):
        raise OSError("the disk is full")

    hub = _hub(name, audit=audit, log=log)
    s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
    lock = hub.lock_take("ann", "tx", 60)
    assert lock.user == "ann", "the lock is taken though its record failed"
    assert any("writing the audit record failed" in m for m in records.tracebacks())
    # the statistics roll fails: logged, the status thread goes on
    rolls = []

    def roll(*_a):
        rolls.append(1)
        raise ZeroDivisionError("a bug")

    hub._stats.roll = roll
    assert _wait(lambda: len(rolls) >= 2, 5), "rolled again after the failure"
    assert any("status update failed" in m for m in records.tracebacks())
    hub.lock_release("ann", "tx")
    # a lock that runs out is announced to the sessions
    sink = CollectSink()
    hub.open_session("web", "w", "viewer", "", False, sink)
    hub.lock_take("ann", "config", 1)
    assert sink.wait(lambda k: any(d.get("action") == "expired" for d in k.of_kind("lock")), 5)
    expired = [d for d in sink.of_kind("lock") if d.get("action") == "expired"][0]
    assert expired["user"] == "ann" and expired["kinds"] == ["config"], expired
    assert hub.lock_holder("config") is None
    hub.close_session(s)
    _done(hub, name)
    print("callbacks: an audit callback and a statistics roll that raise are logged and the "
          "hub goes on; an expired lock is announced  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_sinks()
    test_pure_helpers()
    test_calls_that_fail()
    test_link_that_lies()
    test_reader_failures()
    test_limits_and_odd_sessions()
    test_policy_odds()
    test_callbacks_that_raise()
    print("\nPASS: the CAN hub when things fail")


if __name__ == "__main__":
    main()
