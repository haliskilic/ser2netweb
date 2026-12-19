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
waits slept finely) keeps a periodic job's beats.

Pure Python. Run: python3 tests/can/test_can_scheduler_host.py
"""
import logging
import os
import sys
import threading
import time
import types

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
    print("\nPASS: CAN transmit scheduler with a stand-in host")


if __name__ == "__main__":
    main()
