"""The CAN traffic history's feed (ser2netweb/can/history.py, BusHistory): the edges,
against stand-ins for the hub (its ring: recent(), last_seq()) and for the bus's line of
the history (offer_can, event, lost, open_session, close_session, store, recording).

Checked: a second start() starts no second thread; once stopped, nothing more is taken
(frames, results, link, adapter, events, sessions); one adapter event per state; frames
the queue dropped are taken from the ring while it has them, the rest (and what the ring
no longer has) is a GAP "hub-queue-full" with the sequence numbers; frames seen already
are left out; a full queue still says how many frames the adapter dropped; refusals of a
session that closed are not recorded, those beyond REFUSED_EACH are one tx-refused event
when the feed stops; a failure of the line is logged and the feed goes on; what the line
has no room for when the feed stops is a GAP "history-busy" with its sequence numbers; a
session the store does not attribute keeps no number; a frame of a session that closed
before the history came on opens and closes it there late; a close waiting for frames in
the adapter is written at the end of its grace time with what is still in flight; only
CLOSED_KEPT closed sessions are remembered; bus_event() never raises.

Pure Python, no bus, no store. Run: python3 tests/can/test_can_history_feed_edge.py
"""
from __future__ import annotations

import logging
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.can import history as H
from ser2netweb.can.frame import F_TX, Frame
from ser2netweb.can.history import BusHistory, bus_event
from ser2netweb.can.scheduler import TxOutcome
from ser2netweb.history.records import SID_UNATTRIBUTED

T0 = 1_760_000_000 * 10**9


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class Line:
    """A bus's line of the history: what the feed handed over, in order."""

    def __init__(self):
        self.store = object()
        self.recording = True
        self.room = True
        self.fail_events = 0
        self.items = []          # frames (Frame) and ("tx", sid, frame, result)
        self.events = []
        self.gaps = []
        self.opens = []
        self.closes = []
        self.next_sid = 100
        self.unattributed = False

    def offer_can(self, items, mono_ns=None, *, offset_ns=None):
        if not self.room:
            return False
        for x in items:
            self.items.append(("tx",) + x if type(x) is tuple else x)
        return True

    def event(self, what, user="", sid=0, *, ts=None, mono_ns=None, **details):
        if self.fail_events:
            self.fail_events -= 1
            raise RuntimeError("the store is broken")
        self.events.append((what, user, sid, details))

    def lost(self, count, unit="bytes", why="", sid=0, **details):
        self.gaps.append((count, unit, why, details))

    def open_session(self, kind, peer="", user="", role="", *, ts=None, mono_ns=None, **attrs):
        if self.unattributed:
            return SID_UNATTRIBUTED
        self.next_sid += 1
        self.opens.append((self.next_sid, kind, user, attrs))
        return self.next_sid

    def close_session(self, sid, reason="", *, ts=None, mono_ns=None, **counters):
        self.closes.append((sid, reason, counters))

    def seqs(self):
        return [x.seq for x in self.items if isinstance(x, Frame)]


class Hub:
    """The ring of a hub: frames from `first` to `last`."""

    def __init__(self, first=1, last=0):
        self.bus = SimpleNamespace(id="hist-edge", label=lambda: "hist-edge")
        self.ring = [_f(i) for i in range(first, last + 1)]

    def recent(self, after, n):
        return [f for f in self.ring if f.seq > after][:n]

    def last_seq(self):
        return self.ring[-1].seq if self.ring else 0


def _f(seq, origin=0, flags=0):
    return Frame(seq, T0 + seq * 1000, 0, 0x100 + seq % 7, flags, 1, bytes([seq & 0xFF]), origin)


def _session(sid, user="op", kind="api"):
    return SimpleNamespace(id=sid, kind=kind, peer="10.0.0.1:1", user=user, role="operator",
                           may_tx=True, opened=time.time() - 5, history_sid=0,
                           sink=SimpleNamespace(lost=0), rx_frames=3, tx_ok=2, tx_refused=0,
                           tx_expired=0, tx_failed=0, rx_lost=0)


def _out(sid, result, seq=0, can_id=0x123):
    return TxOutcome(sid, 1, result, seq=seq, ts=T0 + seq, can_id=can_id, data=b"\x01",
                     length=1)


# ------------------------------------------------------------------------ life
def test_start_twice_and_closed():
    line = Line()
    feed = BusHistory(Hub(), line)
    feed.start()
    thread = feed._thread
    feed.start()
    assert feed._thread is thread and thread.is_alive()
    s = _session(1)
    feed.session_open(s)
    feed.adapter("running", confirms_tx=True)
    feed.adapter("running", confirms_tx=True)              # the same state: said once
    feed.adapter("stopped")                                # left out: bus-stop says so
    assert feed.sync(5)
    assert [e[0] for e in line.events] == ["adapter"] and line.events[0][3]["state"] == \
        "running"
    assert s.history_sid == 101 and line.opens[0][2] == "op"
    feed.stop(1.0)
    assert not thread.is_alive()
    before = (list(line.items), list(line.events), list(line.closes))
    feed.frames([_f(1)], dropped=2)
    feed.outcomes([_out(1, "expired")])
    feed.link(SimpleNamespace(state="bus-off", restarts=1, tec=255, rec=0))
    feed.adapter("error", "gone")
    feed.event("flush", "op", 1)
    feed.session_open(_session(2))
    feed.session_close(s)
    assert not feed._q and feed._queued == 0, "nothing more is taken"
    assert (line.items, line.events, line.closes) == before
    assert feed.sync(0.1), "a stopped feed has nothing to wait for"
    print("life: one thread however often started; one adapter event per state; nothing "
          "taken once stopped  OK")


# ------------------------------------------------------------------------ frames
def test_ring_fills_gaps_and_seen_frames_are_left_out():
    hub = Hub(first=5, last=20)          # the ring no longer has 1..4
    line = Line()
    feed = BusHistory(hub, line)
    feed.start()
    try:
        feed.frames([_f(1), _f(2), _f(3)])
        feed.frames([_f(10), _f(11)])     # (4..9 the queue dropped)
        assert feed.sync(5)
        assert line.seqs() == [1, 2, 3, 5, 6, 7, 8, 9, 10, 11], line.seqs()
        assert line.gaps == [(1, "frames", "hub-queue-full", {"first_seq": 4,
                                                              "last_seq": 4})], line.gaps
        assert feed.recovered == 5 and feed.lost == 1
        # frames it has already: left out (all of them, or the older part)
        feed.frames([_f(9), _f(10), _f(11), _f(12)])
        feed.frames([_f(11)])
        assert feed.sync(5)
        assert line.seqs()[-3:] == [10, 11, 12] and line.seqs().count(11) == 1
        # past the end of the ring: what it has, the rest a gap
        feed.frames([_f(30)])
        assert feed.sync(5)
        assert line.seqs()[-9:] == [13, 14, 15, 16, 17, 18, 19, 20, 30], line.seqs()
        assert line.gaps[-1] == (9, "frames", "hub-queue-full", {"first_seq": 21,
                                                                 "last_seq": 29})
        assert feed.lost == 10 and feed.recovered == 13
        d = feed.describe()
        assert d == {"recording": True, "frames": feed.recorded, "recovered": 13, "lost": 10,
                     "queued": 0}, d
    finally:
        feed.stop()
    print("frames: gaps filled from the ring, the rest (and what it no longer has) a GAP "
          "with sequence numbers; frames seen already left out  OK")


def test_full_queue_counts_adapter_drops():
    hub = Hub(first=1, last=3)
    line = Line()
    feed = BusHistory(hub, line, queue_frames=2)
    feed.frames([_f(1), _f(2)])
    feed.frames([_f(3)], dropped=5)                 # no room: the frame goes, the count stays
    feed.frames([_f(3)])                            # no room, nothing else to say: dropped
    assert feed._queued == 2 and feed._dropped == 2 and len(feed._q) == 2
    feed.start()
    try:
        assert feed.sync(5)
        assert (5, "frames", "adapter-dropped", {}) in line.gaps, line.gaps
        assert line.seqs() == [1, 2, 3], "the dropped frame came from the ring"
        assert feed.recovered == 1 and feed.lost == 5
    finally:
        feed.stop()
    print("a full queue: frames dropped and taken from the ring later, the adapter's drop "
          "count still recorded  OK")


def test_history_busy_when_stopping():
    line = Line()
    line.room = False
    feed = BusHistory(Hub(), line)
    s = _session(4)
    feed.session_open(s)
    feed.start()
    try:
        assert feed.sync(5)
        feed.frames([_f(1), _f(2), _f(3)])
        feed.outcomes([_out(4, "expired", seq=0), _out(4, "failed", seq=0)])
        assert _wait(lambda: feed.describe()["queued"] == 5), feed.describe()
    finally:
        feed.stop(0.5)
    assert not feed._thread.is_alive()
    assert line.items == [] and line.gaps == [(5, "frames", "history-busy",
                                               {"first_seq": 1, "last_seq": 3})], line.gaps
    assert feed.lost == 5 and feed.describe()["queued"] == 0
    print("no room in the history when the feed stops: what is left is a GAP history-busy "
          "with its sequence numbers  OK")


# ------------------------------------------------------------------------ refusals
def test_refusals_closed_sessions_and_the_summary_at_the_end():
    line = Line()
    feed = BusHistory(Hub(), line)
    a, b = _session(1, "ann"), _session(2, "bob")
    feed.session_open(a)
    feed.session_open(b)
    feed.start()
    feed.session_close(b, "client gone")
    feed.outcomes([_out(2, "not-allowed")])          # its client still sending: not recorded
    n = H.REFUSED_EACH + 5
    feed.outcomes([_out(1, "id-not-allowed", can_id=0x100 + i) for i in range(n - 1)]
                  + [_out(1, "locked", can_id=0x7FF)])
    assert feed.sync(5)
    refused = [x for x in line.items if x[0] == "tx" and x[3] == "refused"]
    assert len(refused) == H.REFUSED_EACH, len(refused)
    assert all(x[1] == a.history_sid for x in refused)
    assert [x[2].can_id for x in refused] == [0x100 + i for i in range(H.REFUSED_EACH)]
    assert not any(x[0] == "tx" and x[1] == b.history_sid for x in line.items if
                   type(x) is tuple)
    feed.stop()
    events = [e for e in line.events if e[0] == "tx-refused"]
    assert len(events) == 1, line.events
    _what, _user, sid, d = events[0]
    assert sid == a.history_sid and d["count"] == 5, d
    assert d["refusals"] == {"id-not-allowed": 4, "locked": 1}
    assert d["first_id"] == f"{0x100 + H.REFUSED_EACH:03X}" and d["last_id"] == "7FF"
    print("refusals: none of a closed session; beyond REFUSED_EACH counted into one "
          "tx-refused event when the feed stops  OK")


def test_a_failing_line_is_logged_and_the_feed_goes_on():
    records = []

    class Catch(logging.Handler):
        def emit(self, record):
            records.append(record)
    log = logging.getLogger("test_can_history_feed_edge.fail")
    log.propagate = False
    log.addHandler(Catch())
    line = Line()
    line.fail_events = 1
    feed = BusHistory(Hub(), line, log=log)
    feed.start()
    try:
        feed.event("settings", "op", 0, bitrate=500000)
        assert _wait(lambda: records), "the failure is logged"
        assert records[0].getMessage() == "CAN history of hist-edge: handing over failed"
        assert records[0].exc_info is not None
        feed.event("flush", "op", 0, flushed=3)
        assert feed.sync(5)
        assert [e[0] for e in line.events] == ["flush"]
        assert feed._thread.is_alive()
    finally:
        feed.stop()
    # failing while it stops: it ends
    line = Line()
    feed = BusHistory(Hub(), line, log=log)
    feed.start()
    feed.event("identify", "op", 0)
    feed.sync(5)
    line.fail_events = 5
    n = len(records)
    feed.event("flush", "op", 0)     # (queued, the feed stops before or while it runs it)
    feed.stop(2.0)
    assert not feed._thread.is_alive()
    assert len(records) == n + 1, "logged once, before or while it stopped"
    print("a failure of the line is logged with its traceback, the feed goes on (and ends "
          "when it was stopping)  OK")


# ------------------------------------------------------------------------ sessions
def test_unattributed_and_late_sessions():
    line = Line()
    line.unattributed = True
    feed = BusHistory(Hub(), line)
    feed.start()
    try:
        s = _session(1)
        feed.session_open(s)
        assert feed.sync(5)
        assert s.history_sid == 0 and feed._sids == {}, "no number of the store's kept"
        line.unattributed = False
        # a session that opened and closed while the history was off ...
        line.recording = False
        t = _session(2, "tim")
        feed.session_open(t)
        feed.session_close(t)
        assert feed.sync(5)
        assert line.closes == [] and t.history_sid == 0
        # ... and a frame of it that ended after the history came on: its own
        line.recording = True
        feed.outcomes([_out(2, "expired", seq=0)])
        assert feed.sync(5)
        sid, kind, user, attrs = line.opens[-1]
        assert user == "tim" and attrs["late"] is True and attrs["hub_session"] == 2
        assert line.closes[-1] == (sid, "closed", {"after_close": True}), line.closes
        assert [x for x in line.items if x[0] == "tx"][-1][1:4:2] == (sid, "expired")
        # the next one of it: the number it has now, not opened again
        feed.outcomes([_out(2, "failed", seq=0)])
        assert feed.sync(5)
        assert len([o for o in line.opens if o[2] == "tim"]) == 1
    finally:
        feed.stop()
    print("sessions: one the store does not attribute keeps no number; a frame of a session "
          "closed before the history came on opens and closes it there late  OK")


def test_close_waits_for_frames_in_the_adapter():
    line = Line()
    feed = BusHistory(Hub(), line)
    feed.start()
    try:
        s = _session(3, "cat")
        feed.session_open(s)
        assert feed.sync(5)
        hsid = s.history_sid
        feed.session_close(s, "bye", in_flight=3)
        feed.frames([_f(1, origin=3, flags=F_TX)])       # one echo of it comes in
        feed.outcomes([_out(3, "expired", seq=0)])       # (no frame of the adapter's)
        assert feed.sync(5)
        assert line.closes == [], "it waits for the rest"
        # the grace time ends: written with what is still in flight
        assert _wait(lambda: line.closes, H.CLOSE_GRACE_S + 5), "written at the grace end"
        sid, reason, counters = line.closes[0]
        assert (sid, reason) == (hsid, "bye")
        assert counters["frames_out"] == 2 + 1 and counters["in_flight"] == 2, counters
        assert counters["failed"] == 0 and counters["frames_in"] == 3
        tx = [x for x in line.items if type(x) is tuple]
        assert [(x[1], x[3]) for x in tx] == [(hsid, "ok"), (hsid, "expired")], tx
    finally:
        feed.stop()
    print("a close waiting for frames in the adapter: written at the end of its grace time "
          "with the echoes that came and what is still in flight  OK")


def test_closed_sessions_kept_are_bounded():
    line = Line()
    line.recording = False
    feed = BusHistory(Hub(), line)
    feed.start()
    try:
        n = H.CLOSED_KEPT + 3
        for i in range(1, n + 1):
            s = _session(i)
            feed.session_open(s)
            feed.session_close(s)
        assert feed.sync(10)
        assert len(feed._closed_sessions) == H.CLOSED_KEPT
        assert len(feed._gone) == H.CLOSED_KEPT
        assert 1 not in feed._closed_sessions and n in feed._closed_sessions
        assert feed._open == {}
    finally:
        feed.stop()
    print(f"closed sessions: only the last {H.CLOSED_KEPT} remembered  OK")


def test_bus_event_never_raises():
    bus_event(SimpleNamespace(), "b1", "start", "op")          # no history: nothing
    got = []

    class History:
        def line(self, key):
            if key.endswith("bad"):
                raise RuntimeError("no such line")
            return SimpleNamespace(event=lambda *a, **kw: got.append((key, a, kw)))
    records = []

    class Catch(logging.Handler):
        def emit(self, record):
            records.append(record)
    handler = Catch()
    H.LOG.addHandler(handler)
    propagate, H.LOG.propagate = H.LOG.propagate, False
    try:
        bus_event(SimpleNamespace(history=History()), "busbad", "stop", "op")
        bus_event(SimpleNamespace(history=History()), "bus1", "lease-begin", "ann", 7,
                  peer="10.0.0.2")
    finally:
        H.LOG.removeHandler(handler)
        H.LOG.propagate = propagate
    assert len(records) == 1 and "the stop event was not recorded" in records[0].getMessage()
    assert got == [("c-bus1", ("lease-begin", "ann", 7), {"peer": "10.0.0.2"})], got
    print("bus_event: nothing without a history, a failing line logged, never raised  OK")


def main():
    test_start_twice_and_closed()
    test_ring_fills_gaps_and_seen_frames_are_left_out()
    test_full_queue_counts_adapter_drops()
    test_history_busy_when_stopping()
    test_refusals_closed_sessions_and_the_summary_at_the_end()
    test_a_failing_line_is_logged_and_the_feed_goes_on()
    test_unattributed_and_late_sessions()
    test_close_waits_for_frames_in_the_adapter()
    test_closed_sessions_kept_are_bounded()
    test_bus_event_never_raises()
    print("\nPASS: CAN history feed edges")


if __name__ == "__main__":
    main()
