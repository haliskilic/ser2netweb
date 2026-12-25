"""The transmit path of a CAN hub when the adapter, the receive side or the policy gets in
its way (ser2netweb/can/scheduler.py with ser2netweb/can/hub.py).

Checked, on the scheduler alone with a scripted adapter: while the adapter takes its time
in send() (a slow or hung serial adapter) snapshot(), submit(), session_counts(),
close_session() and flush() return at once, the path counts as stuck after tx.stuck_ms and
queued frames expire (check()); an echo that comes before send() returns confirms its frame;
a frame the adapter refuses after its session closed, a flush or a refusal gets one result
and does not go back into the queue; pause(wait) and detach(wait) wait for that frame; a
frame whose echo may have been lost with received frames (echoes_lost()) fails as `lost`
instead of marking the path stuck, before and after it got stuck, and a frame nobody
acknowledges still marks it; with the Windows sleep an echo gets the next frame going soon;
a waiting periodic beat goes with refuse_queued() (not the kept user's); a long queue is not
looked through while no frame behind its head can be over.

On the simulated bus: one lost echo does not end transmission; a status read from before a
bus-off does not lift the pause that came with it, and an automatic restart fails what went in
meanwhile, also when its error frames are read after a status read has told it (what was
handed over since then stays); listen only refuses the frames that wait, nothing is stuck afterwards.

Pure Python (no sockets). Run: python3 tests/can/test_can_tx_path.py
"""
import copy
import logging
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import scheduler as sched_mod
from ser2netweb.can.backend import BackendError, BusSettings, TxQueueFull
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import TxRequest
from ser2netweb.can.hub import CanHub, CollectSink
from ser2netweb.can.scheduler import TxScheduler
from ser2netweb.can.sim import SimBackend, SimBus, SimNode, _Out

LOG = logging.getLogger("test_can_tx_path")
HOUR_NS = 3_600_000_000_000


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.002)
    return True


def _req(can_id, data=b"", ref=0, max_age_ns=0):
    return TxRequest(ref, can_id, 0, len(data), data, 0, max_age_ns)


def _session(sid, user="u"):
    return types.SimpleNamespace(id=sid, user=user)


class Host:
    """What the scheduler needs of a hub."""

    def __init__(self, **tx):
        self.bus = CanBusConfig.from_dict({
            "name": "h", "adapter": {"backend": "sim", "channel": "h"},
            "tx": {"enabled": True, "burst_ms": 0, **tx}})
        self.log = LOG
        self.load = 0.0
        self.outcomes = []
        self._lock = threading.Lock()

    def tx_refusal(self, session, can_id, flags, generated):
        return None

    def tx_outcomes(self, outcomes):
        with self._lock:
            self.outcomes += outcomes

    def tx_estimated(self, entries):
        pass

    def tx_state_changed(self):
        pass

    def load_percent(self):
        return self.load

    def results(self):
        with self._lock:
            return [(o.ref, o.result, o.error) for o in self.outcomes]


class Hangs:
    """send() waits until go() and then raises `error`, or takes the frame."""
    confirms_tx = True

    def __init__(self):
        self.taken = []
        self.inside = threading.Event()
        self.free = threading.Event()
        self.error = None

    def send(self, can_id, flags, length, data):
        self.inside.set()
        assert self.free.wait(30), "the test did not let go"
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        self.taken.append((can_id, flags, length, bytes(data)))

    def go(self, error=None):
        self.error = error
        self.free.set()


def _rig(adapter, **tx):
    host = Host(**tx)
    s = TxScheduler(host)
    s.attach(adapter)
    s.start()
    return host, s


def _at_once(what, fn, *args):
    """fn(*args) in a thread: its result, which must come although send() hangs."""
    got = []
    t = threading.Thread(target=lambda: got.append(fn(*args)), daemon=True)
    t.start()
    t.join(5)
    assert got, f"{what} waits for the adapter's send()"
    return got[0]


def _hung(**tx):
    adapter = Hangs()
    host, s = _rig(adapter, **tx)
    a = _session(1)
    s.submit(a, [_req(0x100, b"\x01", 1), _req(0x101, b"\x02", 2)])
    assert adapter.inside.wait(5)
    return adapter, host, s, a


# ------------------------------------------------------------------ the scheduler alone
def test_send_that_hangs():
    adapter, host, s, a = _hung(stuck_ms=50)
    try:
        snap = _at_once("snapshot()", s.snapshot)
        assert (snap["queued"], snap["in_flight"]) == (1, 1), snap
        b = _session(2)
        assert _at_once("submit()", s.submit, b, [_req(0x200, b"", 3, 20_000_000),
                                                  _req(0x201, b"", 4)]) == ["queued"] * 2
        assert _at_once("session_counts()", s.session_counts, 2) == (2, 0)
        # its own thread is held up: the hub's reader looks after the rest

        def looked():
            s.check()
            return s.stuck() and (3, "expired", "") in host.results()
        assert _wait(looked), (s.snapshot(), host.results())
        dropped, inside = _at_once("close_session()", s.close_session, 1)
        assert ([p.ref for p in dropped], inside) == ([2], 1), (dropped, inside)
    finally:
        adapter.go()
    assert _wait(lambda: len(adapter.taken) == 2 and not s.stuck()), s.snapshot()
    assert [f[0] for f in adapter.taken] == [0x100, 0x201]
    s.stop()
    print("a send() that hangs holds up nobody else: status, submit, close; stuck and "
          "expiry go on  OK")


def test_send_that_hangs_then_ends():
    # an echo before send() returns
    adapter, host, s, a = _hung()
    entry, lost, _c = _at_once("on_echo()", s.on_echo, 0x100, 0, 1, b"\x01")
    assert entry is not None and entry.ref == 1 and not lost, (entry, lost)
    adapter.go()
    assert _wait(lambda: len(adapter.taken) == 2)
    assert s.snapshot()["in_flight"] == 1 and s.snapshot()["sent"] == 1, s.snapshot()
    s.stop()
    # refused as full after a flush / a refusal / its session's close: one result each
    for what, act, want in (
            ("flush", lambda s: s.flush(), {(1, "flushed", ""), (2, "flushed", "")}),
            ("flush, the adapter's queue stays", lambda s: s.flush(in_flight=False),
             {(1, "flushed", ""), (2, "flushed", "")}),
            ("refusal", lambda s: s.refuse_queued("locked"),
             {(1, "locked", ""), (2, "locked", "")}),
            ("close", lambda s: s.close_session(1), {(1, "failed", "session-closed")})):
        adapter, host, s, a = _hung()
        _at_once(what, act, s)
        adapter.go(TxQueueFull())
        assert _wait(lambda: set(host.results()) == want), (what, host.results())
        time.sleep(0.02)
        assert len(host.results()) == len(want) and not adapter.taken, (what, host.results())
        snap = s.snapshot()
        assert (snap["queued"], snap["in_flight"]) == (0, 0) and not s._handing, (what, snap)
        s.stop()
    # full without any of these: first in its queue again, the order is kept
    adapter, host, s, a = _hung()
    adapter.go(TxQueueFull())
    assert _wait(lambda: len(adapter.taken) == 2), s.snapshot()
    assert [f[0] for f in adapter.taken] == [0x100, 0x101] and not host.results()
    s.stop()
    # a failure is the frame's; the next one goes
    adapter, host, s, a = _hung()
    adapter.go(BackendError("no"))
    assert _wait(lambda: len(adapter.taken) == 1 and host.results() == [(1, "failed", "no")])
    s.stop()
    print("what becomes of the frame in a slow send(): echo first, flush, refusal, close, "
          "full, failed  OK")


def test_waiting_for_the_hand_over():
    adapter, host, s, a = _hung()
    t0 = time.monotonic()
    s.pause("x", 0.05)
    assert time.monotonic() - t0 >= 0.04, "it waits, for its time at most"
    timer = threading.Timer(0.1, adapter.go)
    timer.start()
    s.pause("x", 10)
    assert len(adapter.taken) == 1, "the adapter has the frame when pause() returns"
    s.resume("x")
    s.stop()
    adapter, host, s, a = _hung()
    timer = threading.Timer(0.1, adapter.go)
    timer.start()
    s.detach("adapter-missing", 10)
    assert len(adapter.taken) == 1 and (1, "failed", "adapter-missing") in host.results()
    s.stop()
    print("pause() and detach() wait (bounded) for the frame the adapter is taking  OK")


class Takes:
    confirms_tx = True

    def __init__(self):
        self.taken = []

    def send(self, can_id, flags, length, data):
        self.taken.append((can_id, flags, length, bytes(data)))


def test_echo_lost_with_received_frames():
    for late in (False, True):   # the loss told before / after the path got stuck
        adapter = Takes()
        host, s = _rig(adapter, window=1, stuck_ms=50)
        a = _session(1)
        s.submit(a, [_req(0x100, b"\x01", 1), _req(0x101, b"\x02", 2)])
        assert _wait(lambda: len(adapter.taken) == 1)
        if late:
            assert _wait(s.stuck)
        s.echoes_lost()
        # the reader is far behind: the echo may still come, the path counts as stuck
        assert _wait(s.stuck), s.snapshot()
        time.sleep(0.05)
        assert not host.results() and len(adapter.taken) == 1, host.results()

        def read_on():
            s.read_ts = time.time_ns()
            return len(adapter.taken) == 2
        assert _wait(read_on), (late, s.snapshot())
        assert _wait(lambda: host.results() == [(1, "failed", "lost")]), host.results()
        # nobody acknowledges the next one: stuck, as before
        assert _wait(lambda: read_on() and s.stuck()), s.snapshot()
        assert s.snapshot()["stuck_frame"]["id"] == "101" and s.snapshot()["failed"] == 1
        s.stop()
    # an echo that did come is `sent` all the same
    adapter = Takes()
    host, s = _rig(adapter, window=1, stuck_ms=50)
    s.submit(_session(1), [_req(0x100, b"\x01", 1)])
    assert _wait(lambda: len(adapter.taken) == 1)
    s.echoes_lost()
    assert _wait(s.stuck)
    entry, lost, changed = s.on_echo(0x100, 0, 1, b"\x01")
    assert entry.ref == 1 and not lost and changed and s.snapshot()["sent"] == 1
    s.stop()
    print("received frames lost: a frame without its echo fails as `lost`, the next goes; "
          "one nobody acknowledges is still found, a late echo still counts  OK")


def test_echo_lost_inside_send():
    # the adapter has the frame, its send() has not returned yet: its echo may be lost too
    adapter, host, s, a = _hung(window=1, stuck_ms=50)
    s.echoes_lost()
    adapter.go()

    def read_on():
        s.read_ts = time.time_ns()
        return host.results() == [(1, "failed", "lost")] and len(adapter.taken) == 2
    assert _wait(read_on), (host.results(), s.snapshot())
    s.stop()
    # an adapter without echoes has none to lose: frames it took are not failed
    adapter = Takes()
    adapter.confirms_tx = False
    host, s = _rig(adapter, window=8, stuck_ms=50)
    host.bus.bus.bitrate = 1000   # (a frame takes about 0.1 s)
    s.submit(_session(1), [_req(0x100, bytes(8), i) for i in range(4)])
    assert _wait(lambda: len(adapter.taken) == 4)
    s.echoes_lost()
    deadline = time.monotonic() + 0.3
    while time.monotonic() < deadline:
        s.read_ts = time.time_ns()
        time.sleep(0.005)
    assert not host.results() and s.snapshot()["failed"] == 0, host.results()
    s.stop()
    print("echoes lost while send() runs: that frame fails as `lost` too; without echoes "
          "none does  OK")


def test_stuck_again_after_a_flush():
    adapter, host, s, a = _hung(stuck_ms=50)

    def stuck():
        s.check()
        return s.stuck()
    assert _wait(stuck)
    _at_once("flush()", s.flush)
    assert not s.stuck() and s.snapshot()["in_flight"] == 0
    s.submit(a, [_req(0x102, b"", 3)])
    assert _wait(stuck, 2), "the adapter still hangs: nothing can go out"
    assert s.snapshot()["stuck_frame"]["id"] == "100"
    adapter.go()
    assert _wait(lambda: len(adapter.taken) == 2 and not s.stuck()), s.snapshot()
    s.stop()
    print("flushed while send() hangs: the path is shown as stuck again  OK")


class Stamps(Takes):
    """Notes when it was given each frame (the test's own looks may be a timer tick apart)."""

    def __init__(self):
        super().__init__()
        self.at = []

    def send(self, can_id, flags, length, data):
        self.at.append(time.perf_counter())
        super().send(can_id, flags, length, data)


def test_echo_ends_the_windows_sleep():
    """With the Windows value, an echo gets the next frame going soon (before, the thread slept
    up to 10 ms while frames waited). The median of many, so a busy computer does not matter."""
    # (fine sleeps only where time.sleep() is fine: Python 3.10 on Windows waits instead)
    fine = sched_mod._fine_sleep_s
    assert [fine("win32", v) for v in ((3, 10), (3, 11), (3, 14))] == [0.0, 0.02, 0.02]
    assert fine("linux", (3, 14)) == 0.0
    old = sched_mod._FINE_SLEEP_S
    coarse = sys.platform == "win32" and sys.version_info < (3, 11)
    sched_mod._FINE_SLEEP_S = old if coarse else 0.02
    try:
        for with_job in (False, True):
            adapter = Stamps()
            host, s = _rig(adapter, window=1, session_queue=1000)
            if with_job:   # (a beat that is due 15 ms on: the thread sleeps finely)
                s.add_job(_session(9), _req(0x7FF, b"\x09"), 15_000_000)
            s.submit(_session(1), [_req(0x100, b"\x01", i + 1) for i in range(100)])
            gaps = []
            for n in range(60):
                assert _wait(lambda n=n: len(adapter.taken) > n), (n, s.snapshot())
                time.sleep(0.003)     # (the thread is waiting by now)
                t0 = time.perf_counter()
                s.on_echo(*adapter.taken[n])
                assert _wait(lambda n=n: len(adapter.taken) > n + 1), (n, s.snapshot())
                gaps.append(adapter.at[n + 1] - t0)
            s.stop()
            half = sorted(gaps)[len(gaps) // 2] * 1000
            assert half < 4, f"{half:.1f} ms from an echo to the next frame (job: {with_job})"
    finally:
        sched_mod._FINE_SLEEP_S = old
    print("the Windows sleep: an echo gets the next frame going within a few ms  OK")


def test_waiting_beats_are_refused():
    adapter = Takes()
    host, s = _rig(adapter, max_load_percent=30)
    host.load = 90.0
    s.add_job(_session(1, "bob"), _req(0x123, b"\x01"), HOUR_NS)
    s.add_job(_session(2, "alice"), _req(0x124, b"\x02"), HOUR_NS)
    assert _wait(lambda: all(j.pending is not None for j in list(s._jobs.values())))
    s.refuse_queued("locked", keep_user="alice")
    host.load = 0.0
    s.kick()
    assert _wait(lambda: len(adapter.taken) == 1), "alice's beat goes"
    time.sleep(0.05)
    assert [f[0] for f in adapter.taken] == [0x124], adapter.taken
    assert [j["skipped"] for j in s.jobs()] == [1, 0], s.jobs()
    s.refuse_queued("tx-disabled")
    s.stop()
    print("a periodic beat that waits goes with the lock / transmission off (skipped)  OK")


class Counting(sched_mod.Pending):
    """Counts how often a frame's end is looked at."""
    __slots__ = ("_end",)
    looks = 0

    @property
    def deadline_ns(self):
        Counting.looks += 1
        return self._end

    @deadline_ns.setter
    def deadline_ns(self, value):
        self._end = value


def test_long_queue_is_not_looked_through():
    old = sched_mod.Pending
    sched_mod.Pending = Counting
    try:
        host = Host(session_queue=20000)
        s = TxScheduler(host)          # (no adapter: the frames wait)
        s.start()
        a = _session(1)
        s.submit(a, [_req(0x100, b"", i + 1, 60_000_000_000) for i in range(5000)])
        Counting.looks = 0
        for _ in range(20):            # each turn is 10 ms and more after the one before
            time.sleep(0.011)
            s.kick()
        assert Counting.looks < 5000, f"{Counting.looks} looks at 5000 waiting frames"
        # one with an earlier end behind them is still found, also after others
        s.submit(a, [_req(0x101, b"", 7001, 30_000_000), _req(0x101, b"", 7002, 90_000_000)])
        for ref in (7001, 7002):
            assert _wait(lambda ref=ref: (ref, "expired", "") in host.results()), ref
        assert s.session_counts(1) == (5000, 0)
        s.stop()
    finally:
        sched_mod.Pending = old
    print("a long queue is looked through only when a frame in it can be over  OK")


# ------------------------------------------------------------------ with the hub
def _hub(name, factory=None, **sections):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": 125000, "listen_only": False, **sections.get("bus", {})},
         "tx": {"enabled": True, "stuck_ms": 100, **sections.get("tx", {})}}
    hub = CanHub(CanBusConfig.from_dict(d), log=LOG, backend_factory=factory)
    hub.reopen_s = 0.1
    hub.start()
    assert _wait(lambda: hub.state == "running"), hub.state
    return hub


def _results(sink):
    return {e["ref"]: (e["result"], e.get("error", "")) for e in sink.of_kind("tx")}


class DropsAnEcho(SimBackend):
    """Loses one echo and counts it, as a receive buffer that ran over does."""
    drop = False

    def _deliver(self, batch):
        if self.drop and any(r.own for r in batch):
            self.drop = False
            batch = [r for r in batch if not r.own]
            with self._cv:
                self._dropped += 1
        super()._deliver(batch)


def test_hub_goes_on_after_a_lost_echo():
    name = "txp-lost"
    made = []

    def factory(b):
        made.append(DropsAnEcho(b))
        return made[-1]
    peer = SimNode(name, "peer", 125000)
    hub = _hub(name, factory)
    sink = CollectSink()
    s = hub.open_session("api", "op", "operator", "", True, sink)
    made[-1].drop = True
    hub.submit(s, [_req(0x100, b"\x01", 1)])
    assert _wait(lambda: hub.sched.stuck()), hub.sched.snapshot()
    peer.send(0x700, b"\x07")       # the loss is told with the next frame that gets through
    assert sink.wait(lambda k: 1 in _results(k), 5), _results(sink)
    assert _results(sink)[1] == ("failed", "lost") and not hub.sched.stuck()
    hub.submit(s, [_req(0x101, b"\x02", 2)])
    assert sink.wait(lambda k: 2 in _results(k), 5) and _results(sink)[2][0] == "sent", \
        _results(sink)
    hub.stop()
    SimBus.discard(name)
    print("hub: one echo lost with received frames ends nothing, the next frame is sent  OK")


class SlowStatus(SimBackend):
    """link_info() gives the state it read before `gate` was opened."""
    gate = None

    def link_info(self):
        link = super().link_info()
        gate = self.gate
        if gate is not None and threading.current_thread().name.startswith("can-status"):
            self.read.set()
            gate.wait(10)
        return link


def _bus_off(backend):
    """The simulated adapter goes bus-off now (as after enough failed frames)."""
    bus, node = backend._attached()
    out = _Out()
    with bus._cv:
        node.tec = 256
        bus._update_state(node, out)
    bus._deliver(out)


def test_old_status_after_bus_off():
    name = "txp-busoff"
    made = []

    def factory(b):
        made.append(SlowStatus(b))
        return made[-1]
    peer = SimNode(name, "peer", 125000)
    hub = _hub(name, factory, bus={"restart_ms": 1500}, tx={"max_age_ms": 60000})
    b = made[-1]
    sink = CollectSink()
    s = hub.open_session("api", "op", "operator", "", True, sink)
    b.read = threading.Event()
    b.gate = gate = threading.Event()
    assert b.read.wait(5)                 # the status thread has its answer: error active
    _bus_off(b)
    off = time.monotonic()
    assert _wait(lambda: "bus-off" in hub.sched.paused()), hub.sched.snapshot()
    hub.submit(s, [_req(0x100 + i, b"\x01", i + 1) for i in range(8)])
    b.gate = None
    gate.set()                            # ... and looks at it now
    time.sleep(0.05)
    paused = "bus-off" in hub.sched.paused()
    assert paused or time.monotonic() - off > 1.4, "an old status read resumed transmission"
    assert sink.wait(lambda k: len(_results(k)) == 8, 15), (_results(sink), hub.sched.snapshot())
    assert all(r == ("sent", "") for r in _results(sink).values()), _results(sink)
    # what went in although the adapter was bus-off fails at its restart; the next one goes
    _bus_off(b)
    assert _wait(lambda: "bus-off" in hub.sched.paused())
    hub.sched.resume("bus-off")
    hub.submit(s, [_req(0x200 + i, b"\x02", 20 + i) for i in range(4)])
    assert sink.wait(lambda k: len(_results(k)) == 12, 15), hub.sched.snapshot()
    hub.submit(s, [_req(0x300, b"\x03", 30)])
    assert sink.wait(lambda k: 30 in _results(k), 10) and _results(sink)[30][0] == "sent", \
        (_results(sink), hub.sched.snapshot())
    assert not hub.sched.stuck()
    peer.close()
    hub.stop()
    SimBus.discard(name)
    print("hub: an old status read does not lift the bus-off pause; a restart leaves "
          "nothing in flight  OK")


class LateReader(SimBackend):
    """recv() keeps back what it read while `gate` is closed."""
    gate = None

    def recv(self, timeout):
        batch = super().recv(timeout)
        gate = self.gate
        if gate is not None and batch:
            gate.wait(20)
        return batch


class Loop:
    """A hub that is bus-off, with a frame in flight from before; the reader has not come to
    the restart's error frame (`also`: nor to the bus-off's) when the status tells it."""

    def __init__(self, name, also):
        made = []

        def factory(b):
            made.append(LateReader(b))
            return made[-1]
        self.name, self.peer = name, SimNode(name, "peer", 125000)
        self.hub = _hub(name, factory, bus={"restart_ms": 0},
                        tx={"max_age_ms": 60000, "stuck_ms": 20000})
        self.b, self.sink = made[-1], CollectSink()
        self.s = self.hub.open_session("api", "op", "operator", "", True, self.sink)
        self.gate = threading.Event()
        if also:
            self.b.gate = self.gate
        _bus_off(self.b)
        assert _wait(self.paused), self.hub.sched.snapshot()   # (`also`: the status saw it)
        if not also:
            assert _wait(lambda: self.hub.snapshot()["link"]["state"] == "bus-off")
        self.b.gate = self.gate
        # one that went in although the adapter was bus-off
        self.hub.sched.resume("bus-off")
        self.hub.submit(self.s, [_req(0x200, b"\x02", 100)])
        assert _wait(lambda: self.hub.sched.snapshot()["in_flight"] == 1)
        self.hub.sched.pause("bus-off")
        self.hub.submit(self.s, [_req(0x100 + i, b"\x01", i + 1) for i in range(8)])
        self.b.restart()
        assert _wait(lambda: not self.paused()), "the status did not tell the restart"
        # frames from after the restart are inside the adapter
        assert _wait(lambda: self.hub.sched.snapshot()["in_flight"] > 1), \
            self.hub.sched.snapshot()
        assert not _results(self.sink), _results(self.sink)

    def paused(self):
        return "bus-off" in self.hub.sched.paused()

    def close(self):
        self.gate.set()
        self.peer.close()
        self.hub.stop()
        SimBus.discard(self.name)


def test_restart_told_late():
    for also in (False, True):
        x = Loop(f"txp-late{also:d}", also)
        x.gate.set()              # ... and now the reader comes to them
        x.b.gate = None
        assert x.sink.wait(lambda k: len(_results(k)) == 9, 15), \
            (also, _results(x.sink), x.hub.sched.snapshot())
        got = _results(x.sink)
        assert got.pop(100)[0] == "failed", got     # (from before the restart)
        assert all(r == ("sent", "") for r in got.values()), (also, got)
        assert not x.paused() and not x.hub.sched.stuck()
        # the next bus-off is a new one: it pauses, and ends all that is in flight
        _bus_off(x.b)
        assert _wait(x.paused), "the next bus-off does not pause"
        x.hub.sched.resume("bus-off")
        x.hub.submit(x.s, [_req(0x300 + i, b"\x03", 200 + i) for i in range(3)])
        assert _wait(lambda x=x: x.hub.sched.snapshot()["in_flight"] == 3)
        x.b.restart()
        assert x.sink.wait(lambda k: len(_results(k)) == 12, 10), x.hub.sched.snapshot()
        x.close()
    # the restart's error frame never comes: the bus-off after it counts all the same
    x = Loop("txp-late-lost", False)
    hub, (upto, ts, _at) = x.hub, x.hub._restart_seen
    assert upto == 1, upto
    hub._bus_off_state(True, "bus-off", ts=ts + 1)
    got = _results(x.sink)
    assert x.paused() and hub.sched.snapshot()["in_flight"] == 0 and len(got) > 1, got
    assert set(got.values()) == {("failed", "bus-off")}, got
    assert hub._restart_seen is None
    x.close()
    print("hub: the error frames of a restart that the status told first end only what was "
          "handed over before it; the next bus-off ends all  OK")


def test_listen_only_refuses_what_waits():
    name = "txp-listen"
    hub = _hub(name, tx={"window": 1, "max_age_ms": 60000})     # (nobody acknowledges)
    sink = CollectSink()
    s = hub.open_session("web", "root", "admin", "", True, sink)
    hub.submit(s, [_req(0x100 + i, b"\x01", i + 1) for i in range(20)])
    assert _wait(lambda: hub.sched.stuck()), hub.sched.snapshot()
    out = hub.settings_set(s, BusSettings(bitrate=125000, listen_only=True))
    assert out["ok"], out
    assert sink.wait(lambda k: len(_results(k)) == 20, 5), (_results(sink), hub.sched.snapshot())
    got = _results(sink)
    assert got.pop(1) == ("failed", "settings"), got
    assert set(got.values()) == {("listen-only", "")}, got
    snap = hub.sched.snapshot()
    assert not snap["stuck"] and not snap["in_flight"] and not snap["queued"], snap
    hub.stop()
    SimBus.discard(name)
    print("hub: listen only refuses the frames that wait, nothing is stuck  OK")


def test_transmission_off_ends_a_waiting_beat():
    name = "txp-off"
    peer = SimNode(name, "peer", 125000)
    hub = _hub(name, tx={"max_load_percent": 30})
    hub._stats.load_percent = 90.0
    hub._stats.roll = lambda *_a: None
    s = hub.open_session("native", "bob", "operator", "", True, CollectSink())
    hub.periodic_add(s, _req(0x123, b"\x01"), HOUR_NS)
    assert _wait(lambda: all(j.pending is not None for j in list(hub.sched._jobs.values())))
    bus = copy.deepcopy(hub.bus)
    bus.tx.enabled = False
    assert hub.update(bus)
    hub._stats.load_percent = 0.0
    hub.sched.kick()
    time.sleep(0.1)
    assert not peer.frames(), peer.frames()
    hub.stop()
    SimBus.discard(name)
    print("hub: a waiting periodic frame does not go out after transmission went off  OK")


def main():
    logging.basicConfig(level=logging.CRITICAL)
    test_send_that_hangs()
    test_send_that_hangs_then_ends()
    test_waiting_for_the_hand_over()
    test_echo_lost_with_received_frames()
    test_echo_lost_inside_send()
    test_stuck_again_after_a_flush()
    test_echo_ends_the_windows_sleep()
    test_waiting_beats_are_refused()
    test_long_queue_is_not_looked_through()
    test_hub_goes_on_after_a_lost_echo()
    test_old_status_after_bus_off()
    test_restart_told_late()
    test_listen_only_refuses_what_waits()
    test_transmission_off_ends_a_waiting_beat()
    print("\nPASS: the CAN transmit path")


if __name__ == "__main__":
    main()
