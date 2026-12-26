"""The transmit scheduler (ser2netweb/can/scheduler.py) on its own: a stand-in host and an
adapter the test scripts, no hub, no bus.

Checked: frame_problem() for every malformed request (flags, remote CAN FD frames, raw DLC
rules, lengths); a second start() keeps the one thread; pause()/paused(); an echo that
matches nothing frees nothing, one for the second frame in flight fails the first as
`lost` (a periodic beat's too); a failed echo counts against the job; update_job() of an
unknown job; jobs(sid) per session; stuck() and session_counts(); a frame behind the head
of a queue expires at the full scan; periodic beats beyond the rate limit are skipped; an
adapter that is full (TxQueueFull) is tried again, one that fails a send (BackendError /
OSError) fails that frame with the reason and goes on; an adapter without echoes: frames
(and periodic beats) are sent after their estimated time on the wire, the data phase of a
CAN FD frame at the data bit rate, and handed() back without a host that does it; a host
callback that raises is logged and transmission goes on; the Windows timer path (short
waits slept finely) keeps a periodic job's beats. (3.12.0) The burst for a lone sender:
the window until `window` frames are confirmed, then tx.burst_ms of bus time; a second
session's frame goes in at the window, ahead of the first session's next; no burst while
a periodic job runs, after a stuck path, a lost or failed (no-ack) frame or an error frame
until `window` frames are confirmed again; at most BURST_MAX frames and the adapter's queue
(tx_capacity, or for BURST_FORGET_NS what it held when it said it was full, also as an
error it did not recognise beyond the window); a frame whose max_age would be over before
the burst ahead of it is on the bus waits and expires; a frame handed in a burst counts as
stuck later by the bus time ahead; burst_ms 0 is the window as before; an adapter without
echoes never bursts.

Pure Python. Run: python3 tests/can/test_can_scheduler_host.py
"""
import logging
import os
import sys
import threading
import time
import types
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import scheduler as sched_mod
from ser2netweb.can.backend import BackendError, TxQueueFull
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD,
                                  F_RAW_DLC_SHIFT, F_TX, TxRequest, frame_bits)
from ser2netweb.can.scheduler import TxScheduler, frame_problem

LOG = logging.getLogger("test_can_scheduler_host")


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.002)
    return True


def _req(can_id, data=b"", ref=0, flags=0, max_age_ns=0, length=None):
    return TxRequest(ref, can_id, flags, len(data) if length is None else length, data, 0,
                     max_age_ns)


class Host:
    """What the scheduler needs of a hub; outcomes collected."""

    def __init__(self, **tx):
        self.bus = CanBusConfig.from_dict({
            "name": "h", "adapter": {"backend": "sim", "channel": "h"},
            "bus": {"bitrate": 500_000, "fd": True, "data_bitrate": 2_000_000},
            "tx": {"enabled": True, **tx}})
        self.log = LOG
        self.outcomes = []
        self.estimated = []
        self.changes = 0
        self.refuse = None
        self.raise_once = 0
        self._lock = threading.Lock()

    def tx_refusal(self, session, can_id, flags, generated):
        return self.refuse

    def tx_outcomes(self, outcomes):
        with self._lock:
            if self.raise_once:
                self.raise_once -= 1
                raise RuntimeError("the hub's delivery broke")
            self.outcomes += outcomes

    def tx_estimated(self, entries):
        with self._lock:
            self.estimated += list(entries)

    def tx_state_changed(self):
        self.changes += 1

    def load_percent(self):
        return 0.0

    def results(self):
        with self._lock:
            return [(o.ref, o.result, o.error) for o in self.outcomes if not o.job]


class Adapter:
    """send() as the test says: raise what is in `fail` (one per send), else take it."""

    def __init__(self, confirms=True):
        self.confirms_tx = confirms
        self.sent = []
        self.fail = []
        self._lock = threading.Lock()

    def send(self, can_id, flags, length, data):
        with self._lock:
            if self.fail:
                e = self.fail.pop(0)
                if e is not None:
                    raise e
            self.sent.append((can_id, flags, length, bytes(data)))

    def count(self):
        with self._lock:
            return len(self.sent)


def _session(sid=1, user="u"):
    return types.SimpleNamespace(id=sid, user=user)


def test_frame_problem():
    raw9 = 9 << F_RAW_DLC_SHIFT
    cases = [
        ((0x123, 0, 2, b"\x01\x02"), None),
        ((CAN_ERR_FLAG | 1, 0, 0, b""), "bad-frame"),
        ((-1, 0, 0, b""), "bad-frame"),
        ((0x1_0000_0000, 0, 0, b""), "bad-frame"),
        ((0x800, 0, 0, b""), "bad-frame"),                     # 12 bits without the EFF flag
        ((CAN_EFF_FLAG | 0x1FFFFFFF, 0, 0, b""), None),
        ((0x123, F_TX, 0, b""), "bad-frame"),                  # a flag a request can't have
        ((0x123, F_BRS, 0, b""), "bad-frame"),                 # BRS without FD
        ((0x123 | CAN_RTR_FLAG, F_FD, 0, b""), "bad-frame"),   # CAN FD has no remote frames
        ((0x123, F_FD | raw9, 8, bytes(8)), "bad-frame"),      # raw DLC on a CAN FD frame
        ((0x123, raw9, 7, bytes(7)), "bad-frame"),             # raw DLC with 7 bytes
        ((0x123, 3 << F_RAW_DLC_SHIFT, 8, bytes(8)), "bad-frame"),
        ((0x123, raw9, 8, bytes(8)), None),
        ((0x123, 15 << F_RAW_DLC_SHIFT, 8, bytes(8)), None),
        ((0x123, 0, 9, bytes(9)), "bad-length"),
        ((0x123, F_FD, 9, bytes(9)), "bad-length"),
        ((0x123, F_FD | F_BRS, 12, bytes(12)), None),
        ((0x123 | CAN_RTR_FLAG, 0, 4, b""), None),
        ((0x123 | CAN_RTR_FLAG, 0, 1, b"\x01"), "bad-length"),
        ((0x123, 0, 2, b"\x01"), "bad-length"),
    ]
    for args, want in cases:
        assert frame_problem(*args) == want, (args, frame_problem(*args), want)
    print(f"frame_problem(): {len(cases)} requests, each refused for its reason or taken  OK")


def test_echo_matching_jobs_and_status():
    host = Host(window=4)
    s = TxScheduler(host)
    s.start()
    thread = s._thread
    s.start()
    assert s._thread is thread, "a second start() keeps the thread"
    s.pause("test")
    assert s.paused() == frozenset({"test"})
    adapter = Adapter()
    s.attach(adapter)
    a, b = _session(1), _session(2)
    assert s.submit(a, [_req(0x100, b"\x01", ref=1), _req(0x101, b"\x02", ref=2)]) == \
        ["queued", "queued"]
    assert s.submit(b, [_req(0x102, b"\x03", ref=3)]) == ["queued"]
    time.sleep(0.02)
    assert adapter.count() == 0 and s.session_counts(1) == (2, 0), "paused: nothing goes"
    s.resume("test")
    assert s.paused() == frozenset()
    assert _wait(lambda: adapter.count() == 3), adapter.sent
    assert s.session_counts(1) == (0, 2) and s.session_counts(2) == (0, 1)
    assert s.session_counts(99) == (0, 0)
    # an echo of nothing in flight
    entry, lost, changed = s.on_echo(0x555, 0, 1, b"\x09")
    assert (entry, lost, changed) == (None, [], False)
    # the echo of the second frame: the first was lost on the way
    entry, lost, changed = s.on_echo(0x101, 0, 1, b"\x02")
    assert entry.ref == 2 and [(o.ref, o.result, o.error) for o in lost] == [(1, "failed",
                                                                            "lost")], lost
    entry, lost, _c = s.on_echo(0x102, 0, 1, b"\x03", failed=True)
    assert entry.ref == 3 and lost == []
    snap = s.snapshot()
    assert (snap["sent"], snap["failed"], snap["in_flight"]) == (1, 2, 0), snap
    assert not s.stuck()
    # periodic jobs: per session, an unknown one can't be updated, failed echoes count
    j1 = s.add_job(a, _req(0x200, b"\x10"), 3_600_000_000_000)
    j2 = s.add_job(b, _req(0x201, b"\x11"), 3_600_000_000_000)
    assert s.update_job("nope", _req(0x1, b"")) is False
    assert s.update_job(j2, _req(0x202, b"\x12")) is True
    assert [j["id"] for j in s.jobs(1)] == [j1] and [j["id"] for j in s.jobs(2)] == [j2]
    assert {j["id"] for j in s.jobs()} == {j1, j2}
    assert _wait(lambda: any(f[0] == 0x200 for f in adapter.sent))
    assert _wait(lambda: any(f[0] == 0x202 for f in adapter.sent))
    # the job's beat fails (its echo says so); the other's echo comes after one lost beat
    entry, lost, _c = s.on_echo(0x200, 0, 1, b"\x10", failed=True)
    assert entry is not None and entry.job is not None
    st = {j["id"]: j for j in s.jobs()}
    assert (st[j1]["failed"], st[j1]["sent"], st[j2]["failed"]) == (1, 0, 0), st
    assert st[j2]["can_id"] == "202" and st[j2]["data"] == "12", st[j2]
    s.stop()
    print("scheduler: one thread, pause, an echo of nothing, a lost frame before an echo, "
          "failed echoes, jobs per session, unknown job, session counts  OK")


def test_lost_job_beat_and_stuck():
    host = Host(window=4, stuck_ms=50)
    s = TxScheduler(host)
    adapter = Adapter()
    s.attach(adapter)
    s.start()
    a = _session(1)
    job = s.add_job(a, _req(0x300, b"\x01"), 3_600_000_000_000)
    assert _wait(lambda: adapter.count() == 1)
    assert s.submit(a, [_req(0x301, b"\x02", ref=7)]) == ["queued"]
    assert _wait(lambda: adapter.count() == 2)
    entry, lost, _c = s.on_echo(0x301, 0, 1, b"\x02")
    assert entry.ref == 7 and len(lost) == 1 and lost[0].job, lost
    assert s.jobs()[0]["failed"] == 1 and s.jobs()[0]["id"] == job
    # nobody acknowledges: stuck after stuck_ms, an echo ends it
    assert s.submit(a, [_req(0x302, b"\x03", ref=8)]) == ["queued"]
    assert _wait(lambda: s.stuck(), 5), s.snapshot()
    assert s.snapshot()["stuck_frame"]["id"] == "302" and host.changes >= 1
    entry, lost, changed = s.on_echo(0x302, 0, 1, b"\x03")
    assert entry.ref == 8 and changed and not s.stuck()
    s.stop()
    print("scheduler: a periodic beat lost before an echo counts as failed; stuck and its "
          "end  OK")


def test_full_expiry_scan():
    host = Host()
    s = TxScheduler(host)
    s.start()                          # no adapter: nothing is fed, queued frames age
    a = _session(1)
    assert s.submit(a, [_req(0x100, b"\x01", ref=1, max_age_ns=60_000_000_000),
                        _req(0x101, b"\x02", ref=2, max_age_ns=30_000_000)]) == ["queued"] * 2
    assert _wait(lambda: (2, "expired", "") in host.results(), 5), host.results()
    assert s.session_counts(1) == (1, 0) and s.snapshot()["expired"] == 1
    assert (1, "expired", "") not in host.results()
    s.stop()
    print("scheduler: a frame behind the head of its queue expires at the full scan  OK")


def test_rate_limited_beats():
    host = Host(rate_limit=1)
    s = TxScheduler(host)
    adapter = Adapter()
    s.attach(adapter)
    s.start()
    a = _session(1)
    s.add_job(a, _req(0x400, b"\x01"), 5_000_000)
    assert _wait(lambda: s.jobs()[0]["skipped"] >= 5, 5), s.jobs()
    assert adapter.count() == 1, "one frame per second for this session"
    s.stop()
    print("scheduler: periodic beats beyond the session's rate limit are skipped  OK")


def test_adapter_full_and_failing():
    host = Host(window=1)
    s = TxScheduler(host)
    adapter = Adapter()
    adapter.fail = [TxQueueFull(), BackendError("controller says no"), OSError(),
                    OSError(105, "No buffer space available")]
    s.attach(adapter)
    s.start()
    a = _session(1)
    assert s.submit(a, [_req(0x100, b"\x01", ref=1), _req(0x101, b"\x02", ref=2),
                        _req(0x102, b"\x03", ref=3)]) == ["queued"] * 3
    assert _wait(lambda: len(host.results()) >= 3, 5), host.results()
    res = host.results()
    assert res[:3] == [(1, "failed", "controller says no"), (2, "failed", "send failed"),
                       (3, "failed", "[Errno 105] No buffer space available")], res
    assert s.snapshot()["failed"] == 3 and adapter.count() == 0
    # a job's beat that the adapter fails: the job counts it, the next beat goes
    adapter.fail = [BackendError("once")]
    s.add_job(a, _req(0x200, b"\x05"), 20_000_000)
    assert _wait(lambda: adapter.count() >= 1, 5), adapter.sent
    assert s.jobs()[0]["failed"] == 1, s.jobs()
    entry, _lost, _c = s.on_echo(0x200, 0, 1, b"\x05")
    assert entry is not None and s.jobs()[0]["sent"] == 1, s.jobs()
    s.stop()
    print("scheduler: an adapter that is full is tried again, one that fails a send fails "
          "that frame with its reason and goes on (a job's beat too)  OK")


def test_no_echoes_estimated():
    host = Host(window=8)
    s = TxScheduler(host)
    adapter = Adapter(confirms=False)
    s.attach(adapter)
    s.start()
    a = _session(1)
    # on the wire one after the other: the CAN FD frame's data phase at 2 Mbit/s, the rest at
    # 500 kbit/s, and 0.2 ms each for the adapter
    wire = 0.0
    for can_id, flags, length in ((0x100, F_FD | F_BRS, 64), (0x101, 0, 8)):
        nominal, data = frame_bits(can_id, flags, length)
        wire += nominal / 500_000 + data / 2_000_000 + 0.0002
    t0 = time.perf_counter()
    assert s.submit(a, [_req(0x100, bytes(64), ref=1, flags=F_FD | F_BRS),
                        _req(0x101, bytes(8), ref=2)]) == ["queued"] * 2
    assert _wait(lambda: len([e for e in host.estimated if e.job is None]) == 2, 5)
    assert time.perf_counter() - t0 >= wire * 0.95, (time.perf_counter() - t0, wire)
    assert [e.ref for e in host.estimated] == [1, 2]
    s.add_job(a, _req(0x300, b"\x01"), 2_000_000, count=3)
    assert _wait(lambda: len([e for e in host.estimated if e.job is not None]) == 3, 5), \
        host.estimated
    assert _wait(lambda: s.close_session(1)[1] == 0, 5), "handed() back: nothing in flight"
    snap = s.snapshot()
    assert snap["sent"] == 5 and snap["in_flight"] == 0 and not snap["confirms"], snap
    s.stop()
    print("scheduler: an adapter without echoes: frames and periodic beats sent after "
          "their time on the wire (data phase at the data bit rate), handed() back  OK")


def test_host_callback_raises():
    host = Host(window=1)
    host.raise_once = 1
    s = TxScheduler(host)
    adapter = Adapter()
    adapter.fail = [BackendError("first")]
    s.attach(adapter)
    s.start()
    a = _session(1)
    s.submit(a, [_req(0x100, b"\x01", ref=1)])
    assert _wait(lambda: host.raise_once == 0, 5)
    s.submit(a, [_req(0x101, b"\x02", ref=2)])
    assert _wait(lambda: adapter.count() == 1, 5), "transmission goes on"
    s.stop()
    print("scheduler: a host callback that raises is logged; transmission goes on  OK")


def test_windows_fine_sleep_path():
    old = sched_mod._FINE_SLEEP_S
    sched_mod._FINE_SLEEP_S = 0.02
    try:
        host = Host(window=4)
        s = TxScheduler(host)
        adapter = Adapter(confirms=False)
        s.attach(adapter)
        s.start()
        a = _session(1)
        s.add_job(a, _req(0x500, b"\x01"), 5_000_000, count=10)
        s.add_job(a, _req(0x501, b"\x02"), 150_000_000, count=2)   # (a longer wait too)
        assert _wait(lambda: sum(1 for f in adapter.sent if f[0] == 0x500) == 10, 10), \
            adapter.sent
        assert _wait(lambda: sum(1 for f in adapter.sent if f[0] == 0x501) == 2, 10)
        s.stop()
    finally:
        sched_mod._FINE_SLEEP_S = old
    print("scheduler: the Windows timer path (short waits slept finely) keeps every beat  OK")


# ---------------------------------------------------------------------- (3.12.0) bursts
class SignalHost(Host):
    """A host with the hub's burst signal: own frames acknowledged since the last error
    frame (`clean`)."""

    def __init__(self, **tx):
        super().__init__(**tx)
        self.clean = 10_000

    def tx_clean(self):
        return self.clean


class EchoAdapter(Adapter):
    """Takes frames; confirm() echoes the oldest ones it holds, in order; `capacity`: what
    its queue holds (tx_capacity), `full_at`: full from that many unconfirmed on (`full`:
    what it raises then, `fulls`: how many times, 0 = always)."""

    def __init__(self, confirms=True, capacity=None, full_at=0, full=TxQueueFull, fulls=0):
        super().__init__(confirms)
        self.tx_capacity = capacity
        self.full_at = full_at
        self.full = full
        self.fulls = fulls
        self.said_full = 0
        self.done = 0

    def send(self, can_id, flags, length, data):
        with self._lock:
            if self.full_at and len(self.sent) - self.done >= self.full_at and \
                    not (self.fulls and self.said_full >= self.fulls):
                self.said_full += 1
                raise self.full()
        super().send(can_id, flags, length, data)

    def held(self):
        with self._lock:
            return len(self.sent) - self.done

    def confirm(self, s, n=1, failed=False):
        for _ in range(n):
            with self._lock:
                frame = self.sent[self.done]
                self.done += 1
            entry, _lost, _c = s.on_echo(*frame, failed=failed)
            assert entry is not None, frame


FRAME_NS = frame_bits(0x100, 0, 8)[0] * 1_000_000_000 // 500_000   # 270 us at 500 kbit/s


def _burst_rig(host, adapter=None, frames=400, sid=1):
    s = TxScheduler(host)
    adapter = adapter or EchoAdapter()
    s.attach(adapter)
    s.start()
    a = _session(sid)
    assert s.submit(a, [_req(0x100 + i % 32, bytes(8), ref=i + 1) for i in range(frames)]) \
        == ["queued"] * frames
    return s, adapter, a


def _settled(s, adapter, count):
    """The adapter holds `count` frames and no more follow."""
    assert _wait(lambda: adapter.held() == count, 5), (adapter.held(), count)
    time.sleep(0.03)
    assert adapter.held() == count and s.snapshot()["in_flight"] == count, \
        (adapter.held(), s.snapshot()["in_flight"], count)


def test_burst_for_a_lone_sender():
    """One session alone: the window until `window` frames are confirmed, then up to
    burst_ms of bus time (8 ms at 500 kbit/s: 29 frames of 270 us); a second session's
    frame goes in as soon as fewer than `window` frames are inside, before the first
    session's next; alone again, the burst comes back."""
    host = SignalHost(window=4, session_queue=1000, max_age_ms=60000, stuck_ms=60000)
    assert host.bus.tx.burst_ms == 8, "on by default"
    s, adapter, _a = _burst_rig(host)
    _settled(s, adapter, 4)              # nothing confirmed yet: the window
    adapter.confirm(s, 4)
    burst = 8_000_000 // FRAME_NS
    _settled(s, adapter, burst)
    with s._cv:
        ahead = [p.ahead_ns for p in s._in_flight]
    assert ahead[-1] == (burst - 1) * FRAME_NS, ahead   # (stuck later by the bus time before)
    # a second session queues: the window from the next frame on
    b = _session(2, "b")
    assert s.submit(b, [_req(0x050, b"\x0b", ref=999)]) == ["queued"]
    handed = adapter.count()
    adapter.confirm(s, 1)
    time.sleep(0.03)
    assert adapter.count() == handed, "nothing goes in while the adapter holds the window"
    adapter.confirm(s, burst - 1 - 4)
    time.sleep(0.03)
    assert adapter.count() == handed and adapter.held() == 4, adapter.held()
    adapter.confirm(s, 1)                # 3 inside: the second session's frame goes next
    assert _wait(lambda: adapter.count() > handed, 5)
    assert adapter.sent[handed][0] == 0x050, adapter.sent[handed]
    # alone again (its frames confirmed all along): the burst at once, 8 ms of bus time
    # with the shorter frame of the other session among them
    _settled(s, adapter, burst + 1)
    with s._cv:
        busy = sum(p.bus_ns for p in s._in_flight)
    assert 8_000_000 - FRAME_NS < busy <= 8_000_000, busy
    s.stop()
    print(f"burst: one sender alone gets {burst} frames (8 ms at 500 kbit/s) inside the "
          "adapter after `window` confirmations; a second session's frame goes at the "
          "window, next; then the burst again  OK")


def test_burst_ends_with_a_job_trouble_and_errors():
    """No burst while a periodic job runs, on a path that confirmed nothing yet (a bus
    nobody acknowledges keeps the window), after it got stuck, a lost or failed (no-ack)
    frame, or an error frame (the host's count of clean frames)."""
    host = SignalHost(window=4, stuck_ms=200, max_age_ms=60000)
    s, adapter, a = _burst_rig(host)
    burst = 8_000_000 // FRAME_NS
    # nobody acknowledges: the window, and stuck
    _settled(s, adapter, 4)
    assert _wait(lambda: s.stuck(), 5) and s._ok == 0
    # the late echoes (the first ends the stuck state; the frames behind it, as old, may
    # make it stuck again meanwhile), then `window` echoes of fresh frames: the burst
    adapter.confirm(s, 4)
    assert _wait(lambda: adapter.held() >= 4, 5), adapter.held()
    adapter.confirm(s, 4)
    _settled(s, adapter, burst)
    # a periodic job starts: the window again
    job = s.add_job(a, _req(0x010, b"\x01"), 3_600_000_000_000)
    adapter.confirm(s, burst)
    assert _wait(lambda: adapter.held() == 4, 5), adapter.held()
    for _ in range(20):                  # (each confirmed frame's place is taken again)
        adapter.confirm(s, 1)
        assert _wait(lambda: adapter.held() == 4, 5), adapter.held()
    time.sleep(0.03)
    assert adapter.held() == 4, adapter.held()
    assert any(f[0] == 0x010 for f in adapter.sent), "the job's beat went"
    s.remove_job(job)
    adapter.confirm(s, adapter.held())
    _settled(s, adapter, burst)
    now = sched_mod._now_ns()
    with s._cv:
        assert s._burst_ns(now, 4) == 8_000_000
    # a failed (one-shot, not acknowledged) echo: the window until 4 more are confirmed
    adapter.confirm(s, 1, failed=True)
    with s._cv:
        assert s._ok == 0 and s._burst_ns(now, 4) == 0
    adapter.confirm(s, 4)
    with s._cv:
        assert s._ok == 4 and s._burst_ns(now, 4) == 8_000_000
    # an error frame on the bus (the host's clean count starts again)
    host.clean = 3
    with s._cv:
        assert s._burst_ns(now, 4) == 0
    host.clean = 4
    # a frame lost before an echo
    with adapter._lock:
        adapter.done += 1                 # (its echo never comes)
    adapter.confirm(s, 1)
    with s._cv:
        assert s._ok == 0 and s._burst_ns(now, 4) == 0
    adapter.confirm(s, adapter.held())
    # stuck in the middle of a burst
    _settled(s, adapter, burst)
    assert _wait(lambda: s.stuck(), 5) and s._ok == 0
    with s._cv:
        assert s._burst_ns(now, 4) == 0
    s.stop()
    print("burst: none while a periodic job runs or before `window` confirmations (a bus "
          "nobody acknowledges keeps the window), none after stuck, lost, failed (no-ack) "
          "or an error frame until `window` frames are confirmed again  OK")


def test_burst_caps_and_off():
    """At most BURST_MAX frames whatever burst_ms says, at most what the adapter's queue
    holds (tx_capacity, or what it held when it said TxQueueFull); burst_ms 0 keeps the
    window as before."""
    host = SignalHost(window=4, burst_ms=50, max_age_ms=60000, stuck_ms=60000)   # 185 frames
    s, adapter, _a = _burst_rig(host)
    _settled(s, adapter, 4)
    adapter.confirm(s, 4)
    _settled(s, adapter, sched_mod.BURST_MAX)
    s.stop()
    far = {"max_age_ms": 60000, "stuck_ms": 60000}   # (not what is checked here)
    s, adapter, _a = _burst_rig(SignalHost(window=4, **far), EchoAdapter(capacity=10))
    _settled(s, adapter, 4)
    adapter.confirm(s, 4)
    _settled(s, adapter, 10)
    s.stop()
    s, adapter, _a = _burst_rig(SignalHost(window=4, **far), EchoAdapter(full_at=12))
    _settled(s, adapter, 4)
    adapter.confirm(s, 4)
    _settled(s, adapter, 12)
    assert s._learned == 12, s._learned
    adapter.confirm(s, 12)
    _settled(s, adapter, 12)
    s.stop()
    # what it held when it was full is forgotten after a while (BURST_FORGET_NS), and when
    # the adapter is attached again
    forget = sched_mod.BURST_FORGET_NS
    sched_mod.BURST_FORGET_NS = 300_000_000
    try:
        s, adapter, _a = _burst_rig(SignalHost(window=4, **far),
                                    EchoAdapter(full_at=12, fulls=1))
        _settled(s, adapter, 4)
        adapter.confirm(s, 4)
        _settled(s, adapter, 12)
        time.sleep(0.35)
        adapter.confirm(s, 12)
        _settled(s, adapter, 8_000_000 // FRAME_NS)
        with s._cv:
            s._learned, s._learned_until = 5, sched_mod._now_ns() + 10**12
        s.attach(adapter)
        with s._cv:
            assert s._learned == 0, s._learned
        s.stop()
    finally:
        sched_mod.BURST_FORGET_NS = forget
    # off: the window, frame for frame as before (max_age and stuck_ms far off: Windows'
    # coarse timers before Python 3.13 make each round take a timer tick or more)
    host = SignalHost(window=4, burst_ms=0, max_age_ms=60000, stuck_ms=60000)
    s, adapter, _a = _burst_rig(host, frames=60)
    for i in range(12):
        _settled(s, adapter, 4)
        adapter.confirm(s, 1)
    _settled(s, adapter, 4)
    assert [f[0] for f in adapter.sent] == [0x100 + i % 32 for i in range(16)], adapter.sent
    s.stop()
    print(f"burst: at most {sched_mod.BURST_MAX} frames, at most the adapter's queue (its "
          "tx_capacity, or for a while what it held when full); burst_ms 0: the window "
          "alone  OK")


def _slots(s):
    with s._cv:
        ends = [p.done_ns for p in s._in_flight]
    return [b - a for a, b in zip(ends, ends[1:])]


def test_no_echoes_no_burst():
    """An adapter without echoes never bursts (3.12.0): the window, each slot the frame's
    time on the wire and 0.2 ms, as before, whatever tx.burst_ms says."""
    host = SignalHost(window=4, session_queue=5000, burst_ms=50)
    s, adapter, _a = _burst_rig(host, EchoAdapter(confirms=False), frames=1500)
    seen = 0
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        with s._cv:
            inside = len(s._in_flight)
        assert inside <= 4, inside
        gaps = _slots(s)
        assert set(gaps) <= {FRAME_NS + 200_000}, gaps
        seen += len(gaps) == 3
        time.sleep(0.002)
    assert seen and adapter.count() > 100, (seen, adapter.count())
    s.stop()
    print("no echoes: never a burst; the window, each slot the frame's time and 0.2 ms  OK")


def test_burst_errors_and_max_age():
    """Beyond the window an error the backend did not recognise as a full queue (a
    BackendError) is taken as one: the frame waits, the bursts stay below what the adapter
    held, the window until `window` frames are confirmed; inside the window it fails the
    frame as before. A frame whose max_age would be over before the burst ahead of it is
    on the bus is not handed over: it expires as it would behind the window."""
    def refusal():
        return BackendError("The adapter refused the frame: VectorOperationError: "
                            "xlCanTransmit failed (XL_ERR_QUEUE_IS_FULL)")
    host = SignalHost(window=4, max_age_ms=60000, stuck_ms=60000)
    s, adapter, _a = _burst_rig(host, EchoAdapter(full_at=12, full=refusal))
    _settled(s, adapter, 4)
    adapter.confirm(s, 4)
    _settled(s, adapter, 12)
    with s._cv:
        assert (s._learned, s._ok) == (12, 0), (s._learned, s._ok)
    adapter.confirm(s, 12)
    _settled(s, adapter, 12)
    assert not [r for r in host.results() if r[1] == "failed"], host.results()
    s.stop()
    # max_age: 100 frames of 20 ms queued at 125 kbit/s (1.08 ms each) on a path that may
    # burst 50 ms (32 frames)
    host = SignalHost(window=4, burst_ms=50)
    host.bus.bus.bitrate = 125_000
    frame_ns = frame_bits(0x200, 0, 8)[0] * 1_000_000_000 // 125_000
    s, adapter, a = _burst_rig(host, frames=4)
    _settled(s, adapter, 4)
    adapter.confirm(s, 4)
    assert s.submit(a, [_req(0x200, bytes(8), ref=1000 + i, max_age_ns=20_000_000)
                        for i in range(100)]) == ["queued"] * 100
    assert _wait(lambda: len(host.results()) >= 100 - adapter.held(), 5), host.results()
    with s._cv:   # (beyond the first 4, the window: those go as they always did)
        late = [(p.ahead_ns, p.deadline_ns - p.sent_ns) for p in list(s._in_flight)[4:]
                if p.ahead_ns > p.deadline_ns - p.sent_ns + frame_ns // 2]
        # (its sent_ns is read a little after the decision: less than a frame's time)
        inside = len(s._in_flight)
    # (none at all: the scheduler woke after they were over, on a very busy computer)
    assert not late and inside <= 20_000_000 // frame_ns + 1, (late, inside)
    assert {r[1] for r in host.results()} == {"expired"}, host.results()
    s.stop()
    print(f"burst: an unrecognised refusal beyond the window waits as a full queue (none "
          f"failed); with max_age 20 ms {inside} of 32 possible frames went in, the rest "
          "expired  OK")


class WireEcho(EchoAdapter):
    """Puts each frame on a modelled wire (back to back at `bitrate`) and echoes it
    `latency_ns` after its end, from a thread of its own; `stalled`: no more echoes."""

    def __init__(self, bitrate, latency_ns=2_000_000):
        super().__init__()
        self.bitrate, self.latency = bitrate, latency_ns
        self.ends = deque()
        self.last_end = 0
        self.sched = None
        self.stalled = self.stop = False
        threading.Thread(target=self._run, daemon=True).start()

    def send(self, can_id, flags, length, data):
        with self._lock:
            t = sched_mod._now_ns()
            self.last_end = max(t, self.last_end) + \
                frame_bits(can_id, flags, length)[0] * 1_000_000_000 // self.bitrate
            self.ends.append(self.last_end)
        super().send(can_id, flags, length, data)

    def _run(self):
        while not self.stop:
            with self._lock:
                due = bool(self.ends) and not self.stalled and \
                    self.ends[0] + self.latency <= sched_mod._now_ns()
                if due:
                    self.ends.popleft()
            if due:
                self.confirm(self.sched)
            else:
                time.sleep(0.0002)


def test_burst_stuck_time():
    """A frame handed in a burst counts as stuck only after tx.stuck_ms plus the bus time
    ahead of it: stuck_ms 50 with a burst of 50 ms (frames of 25 ms, echoes 2 ms after
    their end) is never stuck; when the acknowledgements stop it is stuck all the same."""
    host = SignalHost(window=1, stuck_ms=50, burst_ms=50, session_queue=100)
    host.bus.bus.bitrate = 5_400                    # (an 8-byte frame: 25 ms)
    adapter = WireEcho(5_400)
    s = TxScheduler(host)
    adapter.sched = s
    s.attach(adapter)
    s.start()
    a = _session(1)
    s.submit(a, [_req(0x100, bytes(8), ref=i + 1) for i in range(8)])
    most = 0
    deadline = time.monotonic() + 5
    while adapter.done < 8 and time.monotonic() < deadline:
        most = max(most, adapter.held())
        time.sleep(0.001)
    assert adapter.done == 8 and most == 2, (adapter.done, most)
    assert host.changes == 0, "counted stuck while the echoes came"   # (tx_state_changed)
    adapter.stalled = True
    s.submit(a, [_req(0x100, bytes(8), ref=100 + i) for i in range(4)])
    assert _wait(lambda: s.stuck(), 2), s.snapshot()
    adapter.stop = True
    s.stop()
    print("burst: stuck_ms 50 with a 50 ms burst: no frame counted stuck while echoes come; "
          "stuck once they stop  OK")


def main():
    logging.basicConfig(level=logging.CRITICAL)
    test_frame_problem()
    test_echo_matching_jobs_and_status()
    test_lost_job_beat_and_stuck()
    test_full_expiry_scan()
    test_rate_limited_beats()
    test_adapter_full_and_failing()
    test_no_echoes_estimated()
    test_host_callback_raises()
    test_windows_fine_sleep_path()
    test_burst_for_a_lone_sender()
    test_burst_ends_with_a_job_trouble_and_errors()
    test_burst_caps_and_off()
    test_no_echoes_no_burst()
    test_burst_errors_and_max_age()
    test_burst_stuck_time()
    print("\nPASS: CAN transmit scheduler with a stand-in host")


if __name__ == "__main__":
    main()
