"""Transmission through the CAN hub (ser2netweb/can/scheduler.py), on the simulated bus.

Checked: the next frame is the lowest identifier among the heads of the session queues,
sessions with the same identifier take turns, each session's own order is kept; at most
`tx.window` frames are inside the adapter; a frame nobody acknowledges marks the bus stuck
(nothing more goes in) until an echo comes or flush() drops everything (`flushed`), and
flush() is for operators unless somebody else holds the transmit lock; queued frames
expire after max_age; gap_ns paces a session; periodic jobs keep their absolute deadlines
(no drift over 2 s at 10 ms), skip beats while generated traffic is held back above
tx.max_load_percent, end with their session, and the bus config's own list runs while
transmission is allowed; one-shot frames without an acknowledgement fail with `no-ack`;
bus-off fails what was in flight; transmit and settings locks (holder, admin break,
expiry, queued frames of others refused); settings_set (roles, manage, the `settings`
event, audit); every refusal code in its order; a backend without echoes still reports
`sent` and shows the frames. (3.12.0) A lone sender's burst on an adapter with echoes: more
than the window inside the adapter (tx.burst_ms of bus time), in order; 1500 frames of one sender fill a 500 kbit/s
bus at least 55 % of the time (not on Windows or under coverage); test_window keeps the
window alone with tx.burst_ms 0.

And the adapter changing under the scheduler: a send that finds the adapter away
(AdapterMissing: an interface taken down and up by hand, a bus being opened again) keeps
the frame waiting and the adapter, so frames go again once it takes them; a frame waiting
for its gap while nothing can go does not spin the thread; a settings change the adapter
refused leaves the frames in flight alone, and one that switches listen-only off starts the
bus's own periodic list; a bus restart, and an adapter the backend sets up anew by itself
(reset_guard), fail what was in flight, so nothing stays stuck.

Pure Python on the simulated bus. Run: python3 tests/can/test_can_scheduler.py
"""
import contextlib
import logging
import os
import sys
import threading
import time
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can.backend import AdapterMissing, BusSettings, NotPermitted
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, F_BRS, F_FD, F_TX, ORIGIN_LOCAL,
                                  TxRequest)
from ser2netweb.can.hub import CanHub, CollectSink, HubError
from ser2netweb.can.scheduler import JOB_IN_FLIGHT_MAX
from ser2netweb.can.sim import SimBackend, SimBus, SimNode

RATE = 125000
LOG = logging.getLogger("test_can_scheduler")


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


def _hub(name, *, bus=None, tx=None, factory=None, audit=None, start=True, **extra):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": False, **(bus or {})},
         "tx": {"enabled": True, **(tx or {})}, **extra}
    hub = CanHub(CanBusConfig.from_dict(d), log=LOG, backend_factory=factory, audit=audit)
    hub.reopen_s = 0.1
    if start:
        hub.start()
        assert _wait(lambda: hub.state == "running", 5), hub.snapshot()
    return hub


def _req(can_id, data=b"", ref=0, flags=0, gap_ns=0, max_age_ns=0, length=None):
    return TxRequest(ref, can_id, flags, len(data) if length is None else length, data, gap_ns,
                     max_age_ns)


def _results(sink):
    return [(e["ref"], e["result"], e.get("error", "")) for e in sink.of_kind("tx")]


def _session(hub, user="alice", role="operator", may_tx=True, sink=None, **kw):
    sink = sink or CollectSink()
    return hub.open_session("api", user, role, "", may_tx, sink, **kw), sink


def _blocked(hub, ident=0x7F0):
    """A frame nobody acknowledges in the adapter: the window is full until a peer
    comes (window 1)."""
    s, sink = _session(hub, "blocker")
    hub.submit(s, [_req(ident, b"\xff")])
    assert _wait(lambda: hub.snapshot()["tx"]["in_flight"] == 1, 3)
    return s, sink


def test_priority_pick_and_fifo_per_session():
    name = "tx-prio"
    hub = _hub(name, tx={"window": 1, "stuck_ms": 100})
    _blocked(hub)
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3), "nobody acknowledges: stuck"
    snap = hub.snapshot()["tx"]
    assert snap["stuck_frame"]["id"] == "7F0" and snap["stuck_since"], snap
    a, _ = _session(hub, "a")
    b, _ = _session(hub, "b")
    c, _ = _session(hub, "c")
    hub.submit(a, [_req(0x300, b"a"), _req(0x100, b"a")])
    hub.submit(b, [_req(0x200, b"b"), _req(0x050, b"b")])
    hub.submit(c, [_req(0x400, b"c")])
    assert hub.snapshot()["tx"]["queued"] == 5
    peer = SimNode(name, "peer", RATE)
    assert peer.wait(lambda p: len(p.frames()) == 6, 5)
    order = [hex(f.can_id) for f in peer.frames()]
    # heads 300/200/400 -> 200; then b's 050; then a's 300, then a's 100 (FIFO), then 400
    assert order == ["0x7f0", "0x200", "0x50", "0x300", "0x100", "0x400"], order
    assert not hub.snapshot()["tx"]["stuck"], "an echo ends the stuck state"
    hub.stop()
    SimBus.discard(name)
    print("priority: the lowest identifier among the session heads goes next, each "
          "session's own order kept; stuck while nobody acknowledges, cleared by the echo  OK")


def test_equal_identifiers_take_turns():
    name = "tx-turns"
    hub = _hub(name, tx={"window": 1})
    _blocked(hub)
    a, _ = _session(hub, "a")
    b, _ = _session(hub, "b")
    hub.submit(a, [_req(0x100, b"a" + bytes([i])) for i in range(3)])
    hub.submit(b, [_req(0x100, b"b" + bytes([i])) for i in range(3)])
    peer = SimNode(name, "peer", RATE)
    assert peer.wait(lambda p: len(p.frames()) == 7, 5)
    who = [f.data[:1].decode() for f in peer.frames()[1:]]
    assert who in (list("ababab"), list("bababa")), who
    hub.stop()
    SimBus.discard(name)
    print("fairness: sessions with the same identifier take turns  OK")


class _Watched(SimBackend):
    """Records the most frames the adapter's queue held while the hub fed it."""
    most = 0

    def send(self, can_id, flags, length, data):
        super().send(can_id, flags, length, data)
        _Watched.most = max(_Watched.most, self.link_info().detail["queued"])


def test_window():
    name = "tx-window"
    _Watched.most = 0
    # (tx.burst_ms 0: the window alone, as before 3.12.0; a lone sender's burst:
    # test_burst_for_a_lone_sender)
    hub = _hub(name, tx={"window": 2, "burst_ms": 0}, factory=lambda b: _Watched(b))
    s, sink = _session(hub)
    hub.submit(s, [_req(0x100 + i, bytes([i])) for i in range(10)])
    assert _wait(lambda: hub.snapshot()["tx"]["in_flight"] == 2, 3)
    time.sleep(0.1)
    snap = hub.snapshot()["tx"]
    assert snap["in_flight"] == 2 and snap["queued"] == 8, snap
    assert _wait(lambda: hub.link().detail["queued"] == 2, 3), "(the status thread's view)"
    peer = SimNode(name, "peer", RATE)
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 10, 5)
    assert all(r == "sent" for _ref, r, _e in _results(sink))
    assert _Watched.most == 2, _Watched.most
    assert [f.can_id for f in peer.frames()] == [0x100 + i for i in range(10)]
    hub.stop()
    SimBus.discard(name)
    print("window: at most tx.window frames inside the adapter; the rest wait in the hub  OK")


def test_stuck_and_flush():
    name = "tx-stuck"
    audit = []
    hub = _hub(name, tx={"stuck_ms": 100}, audit=lambda *a: audit.append(a))
    s, sink = _session(hub)
    hub.submit(s, [_req(0x10 + i, ref=i + 1) for i in range(6)])
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3)
    assert sink.wait(lambda k: any(d["tx"]["stuck"] for d in k.of_kind("state")), 2)
    snap = hub.snapshot()["tx"]
    assert snap["in_flight"] == 4 and snap["queued"] == 2, snap
    viewer, _ = _session(hub, "v", "viewer", False)
    try:
        hub.flush(viewer)
        raise AssertionError("a viewer flushed")
    except HubError as e:
        assert e.code == "not-allowed"
    holder, _ = _session(hub, "holder")
    hub.lock_take("holder", ["tx"], 60)
    try:
        hub.flush(s)
        raise AssertionError("flushed under somebody else's transmit lock")
    except HubError as e:
        assert e.code == "locked"
    admin, _ = _session(hub, "root", "admin")
    result = hub.flush(admin)
    assert result == {"ok": True, "flushed": 4, "error": ""}, result
    # the two queued ones went when the transmit lock was taken, the four in flight now
    assert sorted(_results(sink)) == [(1, "flushed", ""), (2, "flushed", ""),
                                      (3, "flushed", ""), (4, "flushed", ""),
                                      (5, "locked", ""), (6, "locked", "")], _results(sink)
    snap = hub.snapshot()["tx"]
    assert not snap["stuck"] and snap["in_flight"] == 0 and snap["queued"] == 0, snap
    assert _wait(lambda: hub.link().detail["queued"] == 0, 3), "the adapter's queue too"
    assert any(a[1] == "can_flush" and "4 frame(s)" in a[2] for a in audit), audit
    hub.lock_release("holder", ["tx"])
    # a periodic job's beats stuck in flight (JOB_IN_FLIGHT_MAX of them, no more), the job
    # removed: the flush counts them too
    job = hub.periodic_add(s, _req(0x321, b"\xAA"), 50_000_000)
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3)
    time.sleep(0.3)
    assert hub.snapshot()["tx"]["in_flight"] == JOB_IN_FLIGHT_MAX
    hub.periodic_remove(s, job)
    assert hub.flush(admin) == {"ok": True, "flushed": JOB_IN_FLIGHT_MAX, "error": ""}
    hub.stop()
    SimBus.discard(name)
    print("stuck + flush: no acknowledgement -> stuck (a `state` event), flush() drops the "
          "adapter's queue and the hub's (`flushed`), operator+ and the lock respected  OK")


def test_flush_by_down_and_up():
    """A flush that takes the interface down and up (kvaser_usb on Linux): the reader sees
    it go and fails what is in flight before the scheduler's flush runs. Those frames were
    dropped by the flush: `flushed`, counted in its result, not `failed`."""
    name = "tx-flush-downup"
    box = {}

    class DownUp(SimBackend):
        def flush_tx(self):
            super().flush_tx()
            hub = box["hub"]
            hub.sched.detach("adapter-missing")   # what the reader does on ENETDOWN
            hub.sched.attach(self)

    hub = _hub(name, tx={"stuck_ms": 100}, factory=lambda bus: DownUp(bus))
    box["hub"] = hub
    s, sink = _session(hub)
    hub.submit(s, [_req(0x20 + i, ref=i + 1) for i in range(2)])
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3)
    result = hub.flush(s)
    assert result == {"ok": True, "flushed": 2, "error": ""}, result
    assert _wait(lambda: len(_results(sink)) == 2, 2), _results(sink)
    assert sorted(_results(sink)) == [(1, "flushed", ""), (2, "flushed", "")], _results(sink)
    snap = hub.snapshot()["tx"]
    assert snap["failed"] == 0 and snap["flushed"] == 2 and not snap["stuck"], snap
    hub.stop()
    SimBus.discard(name)
    print("flush by down and up: the frames the reader fails meanwhile count as flushed  OK")


def test_expiry_and_gap():
    name = "tx-expiry"
    hub = _hub(name, tx={"window": 1})
    _blocked(hub)
    s, sink = _session(hub)
    hub.submit(s, [_req(0x100, ref=1, max_age_ns=100_000_000),
                   _req(0x101, ref=2, max_age_ns=100_000_000),
                   _req(0x102, ref=3)])   # the bus's 2000 ms
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 2, 3)
    assert _results(sink) == [(1, "expired", ""), (2, "expired", "")]
    assert hub.snapshot()["tx"]["queued"] == 1
    hub.flush(s)
    hub.stop()
    SimBus.discard(name)
    # gap_ns: not before this long after the session's frame before went out
    name = "tx-gap"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name)
    s, sink = _session(hub)
    hub.submit(s, [_req(0x200 + i, ref=i, gap_ns=60_000_000) for i in range(4)])
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 4, 5)
    assert len(peer.frames()) == 4
    stamps = [e["hw"] for e in sink.of_kind("tx")]   # (the adapter's clock: monotonic)
    gaps = [(b - a) / 1e6 for a, b in zip(stamps, stamps[1:], strict=False)]
    assert all(g >= 55 for g in gaps), gaps
    hub.stop()
    SimBus.discard(name)
    print("expiry: a frame not sent within max_age is dropped (`expired`); gap_ns paces a "
          "session's frames  OK")


def test_periodic_without_drift():
    name = "tx-periodic"
    peer = SimNode(name, "peer", 500000)
    hub = _hub(name, bus={"bitrate": 500000})
    s, sink = _session(hub)
    job = hub.periodic_add(s, _req(0x123, b"\x11\x22"), 10_000_000)
    time.sleep(2.05)
    jobs = {j["id"]: j for j in hub.periodic_list(s)}
    hub.periodic_remove(s, job)
    info = jobs[job]
    time.sleep(0.05)
    frames = [f for f in peer.frames() if f.can_id == 0x123]
    n = len(frames)
    # (coarse timers, as Windows' with Python 3.10, skip beats; they are counted)
    assert n >= 50 and n + info["skipped"] >= 190, (n, info)
    beats = n - 1 + info["skipped"]
    mean = (frames[-1].hw - frames[0].hw) / beats / 1e6   # the peer's clock: monotonic
    drift = abs(mean - 10.0) / 10.0
    assert drift < 0.02, (mean, info)
    if not info["skipped"]:
        assert abs(info["measured_period_ms"] - 10) < 1.0, info
    assert info["measured_period_ms"] >= 9, info
    assert not [x for x in sink.of_kind("tx")], "jobs report no per-frame events"
    # other data for a job: from its next beat on, its timer kept; only its session's
    job = hub.periodic_add(s, _req(0x126, b"\x01"), 20_000_000)
    other, _ = _session(hub)
    assert not hub.periodic_update(other, job, _req(0x126, b"\x09"))
    try:
        hub.periodic_update(s, job, _req(0x126, b"\x01", flags=F_FD))
    except HubError as e:
        assert e.code == "fd-on-classic-bus", e.code
    else:
        raise AssertionError("an FD frame on a classic bus")
    assert hub.periodic_update(s, job, _req(0x126, b"\x02\x03"))
    assert peer.wait(lambda p: p.frames()[-1].data == b"\x02\x03", 3)
    assert hub.periodic_list(s)[0]["period_ms"] == 20.0
    hub.periodic_remove(s, job)
    hub.close_session(other)
    # count: that many frames, then the job ends by itself
    hub.periodic_add(s, _req(0x124, b"\x01"), 5_000_000, count=5)
    assert peer.wait(lambda p: len([f for f in p.frames() if f.can_id == 0x124]) == 5, 3)
    assert _wait(lambda: not hub.periodic_list(s), 2)
    # a session's jobs end with it
    hub.periodic_add(s, _req(0x125, b"\x02"), 20_000_000)
    hub.close_session(s)
    assert not hub.periodic_list()
    hub.stop()
    SimBus.discard(name)
    print(f"periodic: absolute deadlines, mean period {mean:.3f} ms over 2 s "
          f"({drift * 100:.2f} % off, {info['skipped']} skipped); count; ends with the "
          "session  OK")


def test_periodic_held_above_max_load():
    name = "tx-maxload"
    peer = SimNode(name, "peer", RATE, queue_depth=5000)
    hub = _hub(name, tx={"max_load_percent": 30})
    s, _ = _session(hub)
    for _ in range(2500):
        peer.send(0x700, bytes(8))   # about 2.7 s of a saturated bus
    assert _wait(lambda: hub.load_percent() > 50, 3), hub.load_percent()
    job = hub.periodic_add(s, _req(0x010, b"\x10"), 20_000_000)
    time.sleep(0.6)
    held = hub.periodic_list(s)[0]
    assert held["skipped"] >= 20 and held["sent"] == 0, held
    peer.flush()
    assert _wait(lambda: hub.load_percent() < 30, 3)
    assert _wait(lambda: hub.periodic_list(s)[0]["sent"] >= 5, 3), hub.periodic_list(s)
    hub.periodic_remove(s, job)
    hub.stop()
    SimBus.discard(name)
    print("max load: generated traffic waits (beats skipped) while the bus load is above "
          "tx.max_load_percent  OK")


def test_hub_owned_periodic_list():
    name = "tx-owned"
    peer = SimNode(name, "peer", RATE)
    jobs = [{"id": "aaaaaaaaaaaa", "can_id": "0F0", "data": "0102", "period_ms": 20},
            {"id": "bbbbbbbbbbbb", "can_id": "0F1", "data": "03", "period_ms": 20,
             "enabled": False}]
    hub = _hub(name, tx={"periodic": jobs})
    assert peer.wait(lambda p: len([f for f in p.frames() if f.can_id == 0xF0]) >= 3, 3)
    listed = hub.periodic_list()
    assert [j["id"] for j in listed] == ["aaaaaaaaaaaa"] and listed[0]["owned"], listed
    assert not [f for f in peer.frames() if f.can_id == 0xF1], "a disabled one does not run"
    cfg = CanBusConfig.from_dict({**hub.bus.to_dict(), "tx": {**hub.bus.tx.__dict__,
                                                              "periodic": []}})
    assert hub.update(cfg)
    assert not hub.periodic_list()
    hub.stop()
    SimBus.discard(name)
    print("tx.periodic: the bus config's own periodic list runs while transmission is "
          "allowed, follows update()  OK")


def test_one_shot_no_ack_and_bus_off():
    name = "tx-oneshot"
    hub = _hub(name, bus={"one_shot": True})
    s, sink = _session(hub)
    monitor = CollectSink()
    hub.open_session("web", "m", "viewer", "", False, monitor, want_errors=False)
    hub.submit(s, [_req(0x55, b"\x01", ref=1)])
    assert sink.wait(lambda k: k.of_kind("tx"), 3)
    assert _results(sink) == [(1, "failed", "no-ack")], _results(sink)
    assert not monitor.all_frames(), "it never was on the bus"
    peer = SimNode(name, "peer", RATE)
    hub.submit(s, [_req(0x56, b"\x02", ref=2)])
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 2, 3)
    assert _results(sink)[1] == (2, "sent", "")
    hub.stop()
    peer.close()
    SimBus.discard(name)
    # bus-off: what is in flight fails; after restart_ms frames go again
    name = "tx-busoff"
    other = SimNode(name, "other", 250000)
    hub = _hub(name, bus={"restart_ms": 300})
    s, sink = _session(hub)
    hub.submit(s, [_req(0x60, ref=1), _req(0x61, ref=2)])
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 2, 5)
    assert _results(sink) == [(1, "failed", "bus-off"), (2, "failed", "bus-off")]
    assert "bus-off" in hub.snapshot()["tx"]["paused"]
    other.close()
    peer = SimNode(name, "peer", RATE)
    assert _wait(lambda: hub.link().state == "error-active", 3), hub.link()
    assert _wait(lambda: not hub.snapshot()["tx"]["paused"], 3)
    hub.submit(s, [_req(0x62, ref=3)])
    assert peer.wait(lambda p: len(p.frames()) == 1, 3)
    hub.stop()
    SimBus.discard(name)
    print("one-shot: an error frame right before the echo -> `failed` (no-ack), not shown as "
          "a frame; bus-off fails what was in flight, sending resumes after the restart  OK")


def test_locks():
    name = "tx-locks"
    peer = SimNode(name, "peer", RATE)
    audit = []
    hub = _hub(name, tx={"operators_may_configure": True}, audit=lambda *a: audit.append(a))
    a1, _ = _session(hub, "alice")
    a2, a2sink = _session(hub, "alice")
    b, bsink = _session(hub, "bob")
    hub.sched.pause("test")              # bob's frame waits in the queue ...
    hub.submit(b, [_req(0x10, ref=1)])
    lock = hub.lock_take("alice", ["tx"], 60, "flashing")
    assert bsink.wait(lambda k: k.of_kind("tx"), 2)
    assert _results(bsink) == [(1, "locked", "")], "... and is refused when alice locks"
    hub.sched.resume("test")
    assert hub.submit(b, [_req(0x11)]) == ["locked"]
    assert hub.submit(a2, [_req(0x12)]) == ["queued"], "every session of the holder"
    assert a2sink.wait(lambda k: _results(k) == [(0, "sent", "")], 3), _results(a2sink)
    assert hub.lock_holder("tx") == "alice" and lock.note == "flashing"
    assert [x.describe()["kinds"] for x in hub.locks()] == [["tx"]]
    try:
        hub.lock_take("bob", ["tx"], 60)
        raise AssertionError("bob took alice's lock")
    except HubError as e:
        assert e.code == "locked" and "alice" in str(e)
    try:
        hub.lock_take("vic", ["tx"], 60, role="viewer")
        raise AssertionError("a viewer took a lock")
    except HubError as e:
        assert e.code == "not-allowed"
    hub.lock_take("root", ["tx"], 60, role="admin", force=True)
    assert hub.lock_holder("tx") == "root"
    assert hub.submit(a1, [_req(0x13)]) == ["locked"]
    assert hub.lock_release("alice", ["tx"]) == [], "not alice's any more"
    assert hub.lock_release("root", ["tx"]) == ["tx"]
    # expiry
    hub.lock_take("alice", ["tx", "config"], 1)
    assert hub.submit(b, [_req(0x14)]) == ["locked"]
    assert _wait(lambda: hub.lock_holder("tx") is None, 3)
    assert hub.submit(b, [_req(0x15)]) == ["queued"]
    assert peer.wait(lambda p: len(p.frames()) == 2, 3)
    assert [f.can_id for f in peer.frames()] == [0x12, 0x15]
    # the settings lock
    hub.lock_take("alice", ["config"], 60)
    try:
        hub.settings_set(b, BusSettings(bitrate=RATE, listen_only=False))
        raise AssertionError("bob changed the settings under alice's lock")
    except HubError as e:
        assert e.code == "locked"
    result = hub.settings_set(a1, BusSettings(bitrate=RATE, listen_only=False,
                                              berr_reporting=False))
    assert result["ok"] and not result["differs"], result
    assert {x[1] for x in audit} >= {"can_lock", "can_unlock", "can_settings"}, audit
    hub.stop()
    SimBus.discard(name)
    print("locks: the transmit lock keeps out other users (their queued frames refused), all "
          "the holder's sessions may send; admin break; expiry; the settings lock  OK")


def test_lock_kinds_told():
    """A lock that lost one of its kinds (released, taken by an admin, renewed alone) is
    told with the kinds it still has."""
    name = "tx-lock-kinds"
    hub = _hub(name)

    def told():
        return sorted((x.user, tuple(x.kinds)) for x in hub.locks())

    hub.lock_take("alice", ["tx", "config"], 60)
    assert told() == [("alice", ("tx", "config"))]
    assert hub.lock_release("alice", ["tx"]) == ["tx"]
    assert told() == [("alice", ("config",))], told()
    assert hub.lock_holder("tx") is None and hub.lock_holder("config") == "alice"
    hub.lock_take("alice", ["tx", "config"], 60)
    hub.lock_take("root", ["tx"], 60, role="admin", force=True)
    assert told() == [("alice", ("config",)), ("root", ("tx",))], told()
    hub.lock_release("root", force=True, role="admin")
    # one kind renewed alone: the other one ends at its own time, and says so
    hub.lock_take("alice", ["tx", "config"], 1)
    _s, sink = _session(hub, "bob")
    hub.lock_take("alice", ["tx"], 60)
    assert sink.wait(lambda k: any(e["action"] == "expired" for e in k.of_kind("lock")), 5)
    ended = next(e for e in sink.of_kind("lock") if e["action"] == "expired")
    assert ended["kinds"] == ["config"] and told() == [("alice", ("tx",))], (ended, told())
    hub.stop()
    SimBus.discard(name)
    print("locks: a lock released, taken over or renewed in part is told with the kinds it "
          "still has  OK")


def test_periodic_frames_are_limited():
    name = "tx-many-jobs"
    hub = _hub(name)
    first, _ = _session(hub, "s0")
    frame = _req(0x123, b"\x01")

    def add(s, n):
        for _ in range(n):
            hub.periodic_add(s, frame, 3_600_000_000_000)

    def refused(s, text):
        try:
            add(s, 1)
        except HubError as e:
            assert e.code == "too-many" and text in e.detail, (e.code, e.detail)
            return
        raise AssertionError(f"one more taken (expected: {text})")

    add(first, 256)
    refused(first, "At most 256 periodic frames per client")
    # the bus's own simulation makes its data itself: not counted, not limited
    hub.periodic_add(first, frame, 3_600_000_000_000, source=lambda: None)
    for i in range(3):
        add(_session(hub, f"s{i + 1}")[0], 256)
    late, _ = _session(hub, "late")
    refused(late, "At most 1024 periodic frames of all clients")
    hub.close_session(first)       # (its own go with it)
    add(late, 1)
    hub.stop()
    SimBus.discard(name)
    print("periodic frames: at most 256 of a client and 1024 of all clients  OK")


def test_settings_set():
    name = "tx-settings"
    audit = []
    hub = _hub(name, audit=lambda *a: audit.append(a))
    op, _ = _session(hub, "op")
    admin, asink = _session(hub, "root", "admin")
    try:
        hub.settings_set(op, BusSettings(bitrate=250000))
        raise AssertionError("an operator changed the settings")
    except HubError as e:
        assert e.code == "not-allowed"
    result = hub.settings_set(admin, BusSettings(bitrate=250000, listen_only=False,
                                                 berr_reporting=False))
    assert result["ok"] and result["actual"]["bitrate"] == 250000, result
    assert hub.link().settings.bitrate == 250000
    assert asink.wait(lambda k: k.of_kind("settings"), 2)
    assert hub.snapshot()["settings"]["wanted"]["bitrate"] == 250000
    assert any(a[1] == "can_settings" and "250000" in a[2] for a in audit), audit
    peer = SimNode(name, "peer", 250000)
    hub.submit(admin, [_req(0x1, b"\x01")])
    assert peer.wait(lambda p: len(p.frames()) == 1, 3)
    hub.stop()
    SimBus.discard(name)
    # what the adapter can't do at all is refused and stays out of the wanted settings
    # (kvaser_usb has no one-shot mode)
    from ser2netweb.can.backend import NotSupported

    class NoOneShot(SimBackend):
        def apply(self, settings):
            if settings.one_shot:
                raise NotSupported("The adapter can't do one-shot mode.")
            super().apply(settings)

    hub = _hub("tx-no-one-shot", factory=lambda bus: NoOneShot(bus))
    admin, _ = _session(hub, "root", "admin")
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, one_shot=True))
    assert not result["ok"] and "one-shot" in result["warning"], result
    assert result["wanted"]["one_shot"] is False and not result["differs"], result
    hub.stop()
    SimBus.discard("tx-no-one-shot")
    hub = _hub("tx-unmanaged", bus={"manage": False})
    admin, _ = _session(hub, "root", "admin")
    try:
        hub.settings_set(admin, BusSettings(bitrate=250000))
        raise AssertionError("bus.manage off, but settings applied")
    except HubError as e:
        assert e.code == "not-managed"
    hub.stop()
    SimBus.discard("tx-unmanaged")
    print("settings_set: admins (operators only when allowed), applied live, a `settings` "
          "event and an audit record; refused when bus.manage is off  OK")


def test_refusal_codes():
    codes = []

    def check(hub, session, req, want):
        got = hub.submit(session, [req])
        assert got == [want], (want, got)
        codes.append(want)

    hub = _hub("tx-codes-stopped", start=False)
    s, sink = _session(hub)
    check(hub, s, _req(0x1), "stopped")
    assert _results(sink) == [(0, "stopped", "")], "a refusal is a `tx` event too, at once"
    hub = _hub("tx-codes-lo", bus={"listen_only": True}, tx={"enabled": False})
    s, _ = _session(hub, may_tx=False)
    check(hub, s, _req(0x1), "listen-only")   # (first in the order)
    hub.stop()
    hub = _hub("tx-codes-off", tx={"enabled": False})
    s, _ = _session(hub, may_tx=False)
    check(hub, s, _req(0x1), "tx-disabled")
    hub.stop()
    hub = _hub("tx-codes", tx={"allow_ids": "100-1FF, 18DA0000x-18DAFFFFx", "rate_limit": 4,
                               "session_queue": 2})
    nope, _ = _session(hub, may_tx=False)
    check(hub, nope, _req(0x100), "not-allowed")
    viewer, _ = _session(hub, "v", "viewer", True)
    check(hub, viewer, _req(0x100), "not-allowed")
    s, _ = _session(hub)
    hub.lock_take("someone", ["tx"], 30)
    check(hub, s, _req(0x100), "locked")
    hub.lock_release("someone")
    check(hub, s, _req(0x200), "id-not-allowed")
    check(hub, s, _req(0x18DB0000 | CAN_EFF_FLAG), "id-not-allowed")
    check(hub, s, _req(0x100, bytes(12), flags=F_FD), "fd-on-classic-bus")
    check(hub, s, _req(0x100, bytes(2), flags=F_BRS), "bad-frame")
    check(hub, s, _req(0x100 | CAN_ERR_FLAG), "bad-frame")
    check(hub, s, _req(0x100, bytes(9)), "bad-length")
    check(hub, s, _req(0x100, bytes(3), length=4), "bad-length")
    hub.sched.pause("test")
    check(hub, s, _req(0x101), "queued")
    check(hub, s, _req(0x102), "queued")
    check(hub, s, _req(0x103), "queue-full")
    check(hub, s, _req(0x104), "queue-full")
    check(hub, s, _req(0x105), "rate-limit")   # 4 per second: the fifth
    hub.sched.resume("test")
    hub.stop()
    SimBus.discard("tx-codes")
    fd = _hub("tx-codes-fd", bus={"fd": True})
    s, _ = _session(fd)
    for length, want in ((12, "queued"), (13, "bad-length"), (64, "queued")):
        check(fd, s, _req(0x100, bytes(length), flags=F_FD | F_BRS), want)
    fd.stop()
    for name in ("tx-codes-stopped", "tx-codes-lo", "tx-codes-off", "tx-codes-fd"):
        SimBus.discard(name)
    want = {"stopped", "listen-only", "tx-disabled", "not-allowed", "locked", "id-not-allowed",
            "fd-on-classic-bus", "bad-frame", "bad-length", "rate-limit", "queue-full"}
    assert want <= set(codes), want - set(codes)
    print("refusals: stopped, listen-only, tx-disabled, not-allowed, locked, id-not-allowed, "
          "fd-on-classic-bus, bad-frame, bad-length, rate-limit, queue-full  OK")


class _NoEcho(SimBackend):
    """A backend without transmit confirmation (its own frames never come back)."""
    confirms_tx = False

    def recv(self, timeout):
        return [r for r in super().recv(timeout) if not r.own]


class _LateEcho(SimBackend):
    """Confirms its own frames 130 ms late, more than a 100 ms period (CANlib on a busy
    Windows computer). The 70 ms to two periods leave room for Windows' 15.6 ms timer
    (Python 3.10 there sleeps in its steps, here and in the scheduler)."""
    LATE_S = 0.130

    def __init__(self, bus):
        super().__init__(bus)
        self._held = deque()

    def recv(self, timeout):
        now = time.monotonic()
        out = []
        for r in super().recv(min(timeout, 0.002)):
            if r.own:
                self._held.append((now + self.LATE_S, r))
            else:
                out.append(r)
        while self._held and self._held[0][0] <= now:
            out.append(self._held.popleft()[1])
        return out


def test_periodic_with_late_echoes():
    """A confirmation later than the period does not cost the next beat (up to
    JOB_IN_FLIGHT_MAX of a job's frames in flight)."""
    name = "tx-late-echo"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name, factory=lambda b: _LateEcho(b))
    s, _sink = _session(hub)
    job = hub.periodic_add(s, _req(0x201, b"\x01"), 100_000_000)
    time.sleep(2.0)
    row = next(j for j in hub.snapshot()["periodic"] if j["id"] == job)
    hub.periodic_remove(s, job)
    # (one beat in flight would skip every other one: about 10 sent, 10 skipped)
    assert row["skipped"] <= 2 and row["sent"] >= 17, row
    assert len([f for f in peer.frames() if f.can_id == 0x201]) >= 17
    hub.stop()
    SimBus.discard(name)
    print(f"periodic with confirmations 130 ms late at a 100 ms period: {row['sent']} sent, "
          f"{row['skipped']} skipped  OK")


def test_backend_without_echoes():
    name = "tx-noecho"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name, tx={"window": 2}, factory=lambda b: _NoEcho(b))
    s, sink = _session(hub)
    monitor = CollectSink()
    hub.open_session("web", "m", "viewer", "", False, monitor)
    hub.submit(s, [_req(0x300 + i, bytes([i]), ref=i) for i in range(5)])
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 5, 5)
    assert all(r == "sent" for _ref, r, _e in _results(sink))
    assert peer.wait(lambda p: len(p.frames()) == 5, 3)
    shown = monitor.all_frames()
    assert [f.can_id for f in shown] == [0x300 + i for i in range(5)]
    assert all(f.flags & F_TX and f.origin == s.id for f in shown)
    assert hub.snapshot()["tx"]["confirms"] is False
    assert ORIGIN_LOCAL == -1
    hub.stop()
    SimBus.discard(name)
    print("no echoes: a slot frees after the frame's estimated time, `sent`, and the frame "
          "is shown as transmitted  OK")


class _GoesDown(SimBackend):
    """An interface taken down and up by hand (ip link set can0 down, then up): send() says
    ENETDOWN (AdapterMissing) while it is down; the reader sees nothing of it."""
    down = False

    def send(self, can_id, flags, length, data):
        if _GoesDown.down:
            raise AdapterMissing("The network interface sim went down.")
        super().send(can_id, flags, length, data)


def test_adapter_away_for_a_send():
    name = "tx-down-up"
    _GoesDown.down = False
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name, factory=lambda b: _GoesDown(b))
    s, sink = _session(hub)
    _GoesDown.down = True
    hub.submit(s, [_req(0x101, b"\x01", ref=1, max_age_ns=10_000_000_000)])
    job = hub.periodic_add(s, _req(0x202, b"\x02"), 10_000_000)
    time.sleep(0.4)
    assert not _results(sink), "a frame the adapter did not take waits: " + str(_results(sink))
    assert hub.state == "running" and hub.snapshot()["tx"]["queued"] == 1
    _GoesDown.down = False   # (the interface is up again: no error reaches the reader)
    assert sink.wait(lambda k: _results(k) == [(1, "sent", "")], 3), _results(sink)
    hub.submit(s, [_req(0x103, b"\x03", ref=2)])
    assert sink.wait(lambda k: (2, "sent", "") in _results(k), 3), _results(sink)
    assert peer.wait(lambda p: len([f for f in p.frames() if f.can_id == 0x202]) >= 10, 3), \
        "the periodic frame goes again"
    row = next(j for j in hub.periodic_list() if j["id"] == job)
    assert row["skipped"] > 0 and row["failed"] == 0, row
    hub.stop()
    SimBus.discard(name)
    print("adapter away for a send (an interface down and up by hand): the frame waits, the "
          "adapter stays the scheduler's, frames and periodic beats go again once it is up  OK")


def test_waiting_gap_frame_does_not_spin():
    name = "tx-gap-idle"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name)
    s, sink = _session(hub)
    sched = hub.sched
    sched.pause("test")      # (as for bus-off, a flush, a settings change)
    hub.submit(s, [_req(0x100, b"\x01", ref=1, gap_ns=1_000_000, max_age_ns=60_000_000_000)])
    turns = []
    real = sched._wait_s
    sched._wait_s = lambda now: (turns.append(now), real(now))[1]
    time.sleep(0.5)
    del sched._wait_s
    sched.resume("test")
    # (a full expiry scan every 10 ms wakes it: about 50 turns)
    assert len(turns) < 200, f"{len(turns)} turns of the transmit thread in 0.5 s"
    assert sink.wait(lambda k: _results(k) == [(1, "sent", "")], 3), _results(sink)
    assert peer.wait(lambda p: len(p.frames()) == 1, 3)
    hub.stop()
    SimBus.discard(name)
    print(f"a frame waiting for its gap while nothing can go: {len(turns)} turns in 0.5 s, no "
          "spinning  OK")


def test_refused_settings_leave_frames_in_flight():
    """A settings change the adapter refused before it changed anything (NotPermitted:
    no helper) leaves the frames inside it alone: they go out and are reported `sent`,
    the window and the stuck state hold."""
    name = "tx-settings-refused"

    class Refusing(_Watched):
        def apply(self, settings):
            raise NotPermitted("Changing the settings of sim needs the ser2netweb helper.")

    _Watched.most = 0
    hub = _hub(name, tx={"window": 2, "stuck_ms": 100}, factory=lambda b: Refusing(b))
    admin, sink = _session(hub, "root", "admin")
    hub.submit(admin, [_req(0x101 + i, bytes([i]), ref=i + 1) for i in range(3)])
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3)
    result = hub.settings_set(admin, BusSettings(bitrate=250000, listen_only=False))
    assert not result["ok"] and "helper" in result["warning"], result
    time.sleep(0.2)
    snap = hub.snapshot()["tx"]
    assert snap["in_flight"] == 2 and snap["queued"] == 1 and snap["stuck"], snap
    assert not _results(sink), _results(sink)
    peer = SimNode(name, "peer", RATE)
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 3, 5), _results(sink)
    assert sorted(_results(sink)) == [(1, "sent", ""), (2, "sent", ""), (3, "sent", "")]
    assert [f.can_id for f in peer.frames()] == [0x101, 0x102, 0x103]
    assert _Watched.most == 2, f"{_Watched.most} frames inside an adapter with a window of 2"
    hub.stop()
    SimBus.discard(name)
    print("a refused settings change: the frames in flight stay (and go out as `sent`), "
          "window and stuck state hold  OK")


def test_listen_only_off_starts_the_periodic_list():
    name = "tx-lo-off"
    peer = SimNode(name, "peer", RATE)
    jobs = [{"id": "cccccccccccc", "can_id": "0F2", "data": "01", "period_ms": 20}]
    hub = _hub(name, bus={"listen_only": True}, tx={"periodic": jobs})
    admin, _ = _session(hub, "root", "admin")
    assert not hub.periodic_list(), "listen-only: the list waits"
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=False,
                                                 berr_reporting=False))
    assert result["ok"], result
    assert [j["id"] for j in hub.periodic_list()] == ["cccccccccccc"], hub.periodic_list()
    assert peer.wait(lambda p: len([f for f in p.frames() if f.can_id == 0xF2]) >= 3, 3)
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=True,
                                                 berr_reporting=False))
    assert result["ok"] and not hub.periodic_list(), hub.periodic_list()
    hub.stop()
    SimBus.discard(name)
    print("listen-only switched off at run time: the bus's own periodic list starts (and "
          "stops when it is switched on again)  OK")


class _NoState(SimBackend):
    """An adapter that reports no state (PCAN, IXXAT ... through python-can: no error
    frames either), whose restart opens its bus again: what was inside it is dropped,
    without an echo."""

    def link_info(self):
        info = super().link_info()
        info.state = "unknown"
        return info

    def recv(self, timeout):
        return [r for r in super().recv(timeout) if not r.can_id & CAN_ERR_FLAG]

    def restart(self):
        bus, node = self._attached()
        with bus._cv:
            node.reset()


def test_bus_restart_fails_what_was_in_flight():
    name = "tx-restart"
    hub = _hub(name, tx={"window": 1, "stuck_ms": 100}, factory=lambda b: _NoState(b))
    s, sink = _session(hub)
    hub.submit(s, [_req(0x111, b"\x01", ref=1)])
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3)
    hub.bus_restart(s)
    assert sink.wait(lambda k: _results(k) == [(1, "failed", "restarted")], 2), _results(sink)
    snap = hub.snapshot()["tx"]
    assert not snap["stuck"] and snap["in_flight"] == 0 and not snap["paused"], snap
    peer = SimNode(name, "peer", RATE)
    hub.submit(s, [_req(0x112, b"\x02", ref=2)])
    assert sink.wait(lambda k: (2, "sent", "") in _results(k), 3), _results(sink)
    hub.stop()
    peer.close()
    SimBus.discard(name)
    print("bus restart: what was inside the adapter fails (`restarted`), nothing stays "
          "stuck  OK")


class _ResetsItself(SimBackend):
    """Sets its adapter up anew by itself, in the status thread, as python-can does when
    another program lets go of a Kvaser channel's settings: the frames inside it are
    dropped, and send() fails meanwhile (the bus is closed). It does so inside the hub's
    reset_guard."""

    def __init__(self, bus):
        super().__init__(bus)
        self.reset_guard = None
        self.reset_now = threading.Event()
        self.reopening = False

    def link_info(self):
        if self.reset_now.is_set():
            self.reset_now.clear()
            guard = self.reset_guard
            with guard("settings") if guard is not None else contextlib.nullcontext():
                self.reopening = True
                bus, node = self._attached()
                with bus._cv:
                    node.reset()
                time.sleep(0.15)   # (python-can's shutdown waits up to 100 ms)
                self.reopening = False
        return super().link_info()

    def send(self, can_id, flags, length, data):
        if self.reopening:
            raise AdapterMissing("The adapter is not open.")
        super().send(can_id, flags, length, data)


def test_backend_resets_by_itself():
    name = "tx-reset-itself"
    hub = _hub(name, tx={"window": 1, "stuck_ms": 100}, factory=lambda b: _ResetsItself(b))
    s, sink = _session(hub)
    hub.submit(s, [_req(0x121, b"\x01", ref=1)])
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 3)
    peer = SimNode(name, "peer", RATE)
    peer.set_online(False)
    job = hub.periodic_add(s, _req(0x2A0, b"\x0A"), 2_000_000)
    backend = hub._backend
    backend.reset_now.set()
    assert sink.wait(lambda k: (1, "failed", "settings") in _results(k), 3), _results(sink)
    peer.set_online(True)
    hub.submit(s, [_req(0x122, b"\x02", ref=2)])
    assert sink.wait(lambda k: (2, "sent", "") in _results(k), 3), _results(sink)
    n = len(peer.frames())
    assert peer.wait(lambda p: len(p.frames()) >= n + 50, 3), "the periodic frame goes on"
    assert hub.sched._backend is backend and hub.state == "running"
    hub.periodic_remove(s, job)
    hub.stop()
    SimBus.discard(name)
    print("an adapter the backend sets up anew by itself: transmission waits meanwhile, what "
          "was in flight fails (`settings`), then it goes on  OK")


def test_burst_for_a_lone_sender():
    """(3.12.0) One session alone on a bus that acknowledges: once `window` frames are
    confirmed, up to tx.burst_ms of bus time inside the adapter (8 ms at 125 kbit/s: 7
    frames of 1.08 ms), each frame in its order."""
    name = "tx-burst"
    _Watched.most = 0
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name, tx={"window": 2}, factory=lambda b: _Watched(b))
    s, sink = _session(hub)
    hub.submit(s, [_req(0x100 + i, bytes(8), ref=i) for i in range(40)])
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 40, 10)
    assert all(r == "sent" for _ref, r, _e in _results(sink))
    assert 2 < _Watched.most <= 7, _Watched.most
    assert [f.can_id for f in peer.frames()] == [0x100 + i for i in range(40)]
    hub.stop()
    SimBus.discard(name)
    print(f"burst: a lone sender had up to {_Watched.most} frames inside the adapter (8 ms "
          "of bus time) with a window of 2, in order  OK")


class _Counting:
    """A sink that counts tx results only (a light one: the measurement's)."""

    def __init__(self, n):
        self.n, self.count, self.results = n, 0, {}
        self.done = threading.Event()

    def frames(self, batch):
        pass

    def event(self, kind, data):
        if kind == "tx":
            self.count += 1
            self.results[data["result"]] = self.results.get(data["result"], 0) + 1
            if self.count >= self.n:
                self.done.set()


def test_burst_fills_the_bus():
    """(3.12.0) What the burst is for: 1500 frames of one sender at 500 kbit/s fill the
    simulated bus at least 55 % of the time (the window alone: 25 to 52 % on an idle
    computer); the best of three runs. Not on Windows or under coverage (timing)."""
    if sys.platform == "win32" or os.environ.get("COVERAGE_PROCESS_START") \
            or os.environ.get("SER2NETWEB_COV_DATA"):
        print("SKIP the burst fill: Windows or a coverage run")
        return
    from ser2netweb.can.frame import frame_bits
    rate, n = 500_000, 1500
    bits = frame_bits(0x100, 0, 8)[0]
    fills = []
    for run in range(3):
        name = f"tx-fill-{run}"
        peer = SimNode(name, "peer", rate)
        hub = _hub(name, bus={"bitrate": rate},
                   tx={"session_queue": 5000, "max_age_ms": 60000})
        sink = _Counting(n)
        s = hub.open_session("api", "fill", "operator", "", True, sink)
        reqs = [_req(0x100 + i % 0x500, bytes(8), ref=i + 1) for i in range(n)]
        t0 = time.perf_counter()
        hub.submit(s, reqs)
        ok = sink.done.wait(60)
        dt = time.perf_counter() - t0
        hub.stop()
        peer.close()
        SimBus.discard(name)
        assert ok and sink.results == {"sent": n}, sink.results
        fills.append(100 * n * bits / rate / dt)
        if fills[-1] >= 55:
            break
    assert max(fills) >= 55, f"bus fill {max(fills):.0f} % (runs {[round(f) for f in fills]})"
    print(f"burst fill: {n} frames at 500 kbit/s fill the bus {max(fills):.0f} % "
          "(at least 55 %)  OK")


def main():
    logging.basicConfig(level=logging.ERROR)
    test_priority_pick_and_fifo_per_session()
    test_equal_identifiers_take_turns()
    test_window()
    test_stuck_and_flush()
    test_flush_by_down_and_up()
    test_expiry_and_gap()
    test_periodic_without_drift()
    test_periodic_held_above_max_load()
    test_hub_owned_periodic_list()
    test_one_shot_no_ack_and_bus_off()
    test_locks()
    test_lock_kinds_told()
    test_periodic_frames_are_limited()
    test_settings_set()
    test_refusal_codes()
    test_periodic_with_late_echoes()
    test_backend_without_echoes()
    test_adapter_away_for_a_send()
    test_waiting_gap_frame_does_not_spin()
    test_refused_settings_leave_frames_in_flight()
    test_listen_only_off_starts_the_periodic_list()
    test_bus_restart_fails_what_was_in_flight()
    test_backend_resets_by_itself()
    test_burst_for_a_lone_sender()
    test_burst_fills_the_bus()
    print("\nPASS: CAN transmission (scheduler)")


if __name__ == "__main__":
    main()
