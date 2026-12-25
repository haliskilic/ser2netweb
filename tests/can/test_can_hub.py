"""The CAN hub (ser2netweb/can/hub.py) on the simulated bus: fan-out, filters, loss
accounting, the ring buffer, statistics, the adapter's life.

Checked: every session gets the frames its filters match, with one sequence number per
frame for all of them (error frames only with want_errors, its own echoes only with
want_own; others see them with F_TX and the sending session as origin); a LoopSink drops
the oldest frames for a slow reader, counts them and reports them in order as a `lost`
event, wakes the loop once per pending batch; the backend's drops reach the totals; a sink
that raises does not hurt the others; recent(after, limit) from the ring buffer; totals,
rates, bus load and the per-identifier table (periods, timeout flag); a missing adapter is
looked for again (by the hub itself, or at once with reopen()) and the sessions carry on; a
managed adapter that is down or unconfigured is set up; the driver-test modes and TDC are
compared, applied and read back (refused with the reason where the adapter lacks one), a
raw DLC is sent only with cc-len8-dlc on; stop() closes the sessions with a `closed`
event; update() takes policy changes live and asks for a restart for adapter or bus
changes; snapshot() has the stable keys and is JSON; identify() blinks the LED of an
adapter that can (operators, 1 to 60 s, audited) and says why not for the others; an
adapter that fails right after it opens (an interface that is down) is looked for every
reopen_s, not in a loop, and the log says it once; the reader goes on after settings an
adapter's driver chokes on and after a set-up of an opened adapter that fails.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_hub.py
"""
import asyncio
import json
import logging
import os
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can.backend import AdapterMissing, BusSettings, NotPermitted, make_backend
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, F_TX,
                                  ORIGIN_BUS, TxRequest)
from ser2netweb.can import hub as hub_mod
from ser2netweb.can.hub import CanHub, CollectSink, HubError, LoopSink
from ser2netweb.can.sim import SimBackend, SimBus, SimNode

RATE = 125000
LOG = logging.getLogger("test_can_hub")
STD = CAN_SFF_MASK | CAN_EFF_FLAG | CAN_RTR_FLAG   # one 11-bit data frame identifier


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _cfg(name, bus=None, tx=None, **extra):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": False, **(bus or {})},
         "tx": {"enabled": True, **(tx or {})}, **extra}
    return CanBusConfig.from_dict(d)


def _hub(name, *, factory=None, audit=None, start=True, **kw):
    hub = CanHub(_cfg(name, **kw), log=LOG, backend_factory=factory, audit=audit)
    hub.reopen_s = 0.1
    if start:
        hub.start()
        assert _wait(lambda: hub.state == "running", 5), hub.snapshot()
    return hub


def _req(can_id, data=b"", ref=0, flags=0):
    return TxRequest(ref, can_id, flags, len(data), data, 0, 0)


def test_fan_out_filters_and_sequence():
    name = "hub-fanout"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name, bus={"berr_reporting": True})
    every, only100, ext, quiet = (CollectSink() for _ in range(4))
    hub.open_session("web", "a", "viewer", "", False, every)
    hub.open_session("web", "b", "viewer", "", False, only100, filters=((0x100, STD),))
    hub.open_session("api", "c", "viewer", "", False, ext,
                     filters=((0x18DA0000 | CAN_EFF_FLAG, 0x1FFF0000 | CAN_EFF_FLAG),))
    hub.open_session("api", "d", "viewer", "", False, quiet, want_errors=False)
    for can_id, data in ((0x100, b"\x01"), (0x101, b"\x02"), (0x18DAF110 | CAN_EFF_FLAG, b"\x03"),
                         (0x100 | CAN_EFF_FLAG, b"\x04"), (0x100 | CAN_RTR_FLAG, b"")):
        peer.send(can_id, data, length=0 if can_id & CAN_RTR_FLAG else None)
    assert every.wait(lambda s: len(s.all_frames()) >= 5, 5)
    # an error frame: the hub's adapter alone with a frame nobody else is there for
    peer.close()
    s = hub.open_session("api", "e", "operator", "", True, CollectSink())
    hub.submit(s, [_req(0x7FF)])
    assert every.wait(lambda k: any(f.can_id & CAN_ERR_FLAG for f in k.all_frames()), 5)
    hub.flush(s)
    frames = every.all_frames()
    seqs = [f.seq for f in frames]
    assert seqs == list(range(1, len(seqs) + 1)), seqs
    assert [f.can_id for f in only100.all_frames() if not f.can_id & CAN_ERR_FLAG] == [0x100]
    assert any(f.can_id & CAN_ERR_FLAG for f in only100.all_frames()), "errors pass filters"
    assert only100.all_frames()[0].seq == frames[0].seq, "the same seq for every session"
    assert [f.can_id for f in ext.all_frames() if not f.can_id & CAN_ERR_FLAG] == [
        0x18DAF110 | CAN_EFF_FLAG]
    assert not any(f.can_id & CAN_ERR_FLAG for f in quiet.all_frames())
    assert len(quiet.all_frames()) == 5
    assert all(f.origin == ORIGIN_BUS and not f.flags & F_TX for f in frames[:5])
    hub.stop()
    SimBus.discard(name)
    print("fan-out: filters (id/mask, extended, remote), want_errors, one seq per frame for "
          "every session  OK")


def test_own_echoes():
    name = "hub-echo"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name)
    sender, monitor, mirror = CollectSink(), CollectSink(), CollectSink()
    a = hub.open_session("api", "alice", "operator", "1.2.3.4:5", True, sender)
    hub.open_session("web", "bob", "viewer", "", False, monitor)
    m = hub.open_session("native", "carol", "operator", "", True, mirror, want_own=True)
    assert hub.submit(a, [_req(0x123, b"\x01\x02", ref=7)]) == ["queued"]
    hub.submit(m, [_req(0x124, b"\x03", ref=8)])
    assert sender.wait(lambda k: k.of_kind("tx"), 3) and mirror.wait(lambda k: k.of_kind("tx"), 3)
    tx = sender.of_kind("tx")[0]
    assert tx["ref"] == 7 and tx["result"] == "sent" and tx["seq"] > 0 and tx["ts"] > 0, tx
    assert monitor.wait(lambda k: len(k.all_frames()) == 2, 3)
    echoes = {f.can_id: f for f in monitor.all_frames()}
    assert echoes[0x123].flags & F_TX and echoes[0x123].origin == a.id
    assert echoes[0x123].seq == tx["seq"]
    assert echoes[0x124].origin == m.id
    assert [f.can_id for f in sender.all_frames()] == [0x124], "not its own echo"
    assert [f.can_id for f in mirror.all_frames()] == [0x123, 0x124], "want_own"
    assert peer.wait(lambda p: len(p.frames()) == 2, 3)
    assert a.tx_ok == 1 and m.tx_ok == 1
    hub.stop()
    SimBus.discard(name)
    print("own echoes: the `tx` event (ref, seq, ts) always, the frame only with want_own; "
          "the others see it with F_TX and the session as origin  OK")


def test_send_audit_while_a_session_ends():
    """The once-a-second record written while close_session() waits for the delivery lock
    still names who sent."""
    name = "hub-audit-race"
    peer = SimNode(name, "peer", RATE)
    audit = []
    hub = _hub(name, audit=lambda *a: audit.append(a))
    s = hub.open_session("api", "ann", "operator", "10.0.0.8", True, CollectSink())
    with hub._deliver_lock:
        hub.submit(s, [_req(0x100, b"\x01")])
        t = threading.Thread(target=hub.close_session, args=(s,))
        t.start()
        assert _wait(lambda: s.closed)
        hub._flush_tx_audit()
    t.join(5)
    sends = [a for a in audit if a[1] == "can_send"]
    assert sends == [("ann", "can_send", "1 frame(s), ids 100", "10.0.0.8")], sends
    hub.stop()
    peer.close()
    SimBus.discard(name)
    print("audit: a send record written while its session ends names the user  OK")


def test_session_on_a_stopped_hub():
    """A client that looked the hub up just before it stopped is told so at once."""
    name = "hub-late"
    hub = _hub(name)
    hub.stop()
    sink = CollectSink()
    s = hub.open_session("native", "ann", "operator", "", True, sink)
    assert sink.of_kind("closed") == [{"reason": "stopped"}], sink.events
    assert s.closed and not hub.sessions()
    hub.close_session(s, "gone")   # (the caller's own close: nothing more)
    assert len(sink.of_kind("closed")) == 1
    hub.start()                    # (started again: sessions stay open)
    assert _wait(lambda: hub.state == "running")
    assert not hub.open_session("native", "ann", "operator", "", True, sink).closed
    hub.stop()
    SimBus.discard(name)
    print("a session opened on a stopped hub is closed at once, with the event  OK")


def test_send_audit_of_a_session_that_ends():
    name = "hub-audit"
    peer = SimNode(name, "peer", RATE)
    audit = []
    hub = _hub(name, audit=lambda *a: audit.append(a))
    s = hub.open_session("slcan", "10.0.0.7", "operator", "10.0.0.7:40001", True, CollectSink())
    hub.submit(s, [_req(0x123, b"\x01"), _req(0x7DF, b"\x02")])
    hub.close_session(s, "gone")
    sends = [a for a in audit if a[1] == "can_send"]
    assert sends == [("10.0.0.7", "can_send", "2 frame(s), ids 123, 7DF", "10.0.0.7:40001")], audit
    hub.stop()
    peer.close()
    SimBus.discard(name)
    print("audit: a session that ends at once still has its send record, with its user and "
          "peer  OK")


class _FakeLoop:
    def __init__(self):
        self.calls = []

    def call_soon_threadsafe(self, cb, *args):
        self.calls.append(cb)


def test_loop_sink_bounds_and_order():
    from ser2netweb.can.frame import Frame

    def frames(a, b):
        return [Frame(i, i, 0, 0x100, 0, 1, b"\x00", 0) for i in range(a, b)]

    loop = _FakeLoop()
    sink = LoopSink(loop, maxlen=100)
    for i in range(30):
        sink.frames(frames(1 + 10 * i, 11 + 10 * i))
    sink.event("tx", {"ref": 1})
    assert len(loop.calls) == 1, "one wake-up for everything that arrived while pending"
    assert sink.pending() == 100 and sink.lost == 200
    first = sink.get_nowait()
    assert first == ("event", "lost", {"count": 200}), first
    got = []
    while (item := sink.get_nowait()) is not None:
        got.append(item)
    assert got[0][0] == "frames" and [f.seq for f in got[0][1]] == list(range(201, 301))
    assert got[1] == ("event", "tx", {"ref": 1})
    # a shared batch is never cut in place
    shared = frames(1, 151)
    sink.frames(shared)
    assert len(shared) == 150
    assert sink.get_nowait() == ("event", "lost", {"count": 50})
    # a second overflow merges with a lost report not yet read
    sink.frames(frames(500, 650))
    item = sink.get_nowait()
    assert item == ("event", "lost", {"count": 50 + 100}), item
    assert sink.lost == 400
    # events are bounded too
    ev = LoopSink(_FakeLoop(), maxlen=10, max_events=5)
    for i in range(8):
        ev.event("tx", {"ref": i})
    items = []
    while (item := ev.get_nowait()) is not None:
        items.append(item)
    # the last max_events events, and the report of the ones dropped
    assert items[0] == ("event", "lost", {"count": 0, "events": 3}), items
    assert [x[2]["ref"] for x in items[1:]] == [3, 4, 5, 6, 7]

    async def consume():
        real = LoopSink(asyncio.get_running_loop(), maxlen=1000)
        threading.Thread(target=lambda: [real.frames(frames(i * 10, i * 10 + 10))
                                         for i in range(50)]).start()
        seen = []
        while len(seen) < 500:
            kind, batch = await asyncio.wait_for(real.get(), 5)
            assert kind == "frames"
            seen += [f.seq for f in batch]
        assert seen == list(range(500)), seen[:20]
        return real

    asyncio.run(consume())
    print("LoopSink: oldest frames dropped and reported in order (merged), shared batches "
          "kept whole, events bounded, one wake-up per pending batch, get() in order  OK")


def test_loop_sink_full_costs_no_more():
    """A client that takes nothing: what comes after its buffer is full costs as much as before
    (the hub's reader fills it, for every client of the bus)."""
    from ser2netweb.can.frame import Frame
    one = [Frame(1, 1, 0, 0x100, 0, 1, b"\x00", 0)]

    def cost(sink, n=300):   # (the thread's own time: the best of a few, a busy computer)
        best = 1e9
        for _ in range(5):
            t0 = time.thread_time_ns()
            for _ in range(n):
                sink.event("tx", {"ref": 1})
                sink.frames(one)
            best = min(best, (time.thread_time_ns() - t0) / n)
        return best

    empty = LoopSink(_FakeLoop(), maxlen=20000)
    full = LoopSink(_FakeLoop(), maxlen=1000)
    for _ in range(20000):
        full.event("tx", {"ref": 1})
    full.frames(one * 1000)
    before, after = cost(empty), cost(full)
    assert after < 50 * max(before, 1000), f"{after:.0f} ns each when full, {before:.0f} empty"
    assert full.pending() == 1000 and full.lost == full.lost_events == 1500, \
        (full.pending(), full.lost, full.lost_events)
    assert full.get_nowait() == ("event", "lost", {"count": 1500, "events": 1500})
    # frames and events stay in their order
    sink = LoopSink(_FakeLoop(), maxlen=10)
    sink.frames(one)
    sink.event("a", {})
    sink.frames(one)
    sink.frames(one)
    sink.event("b", {})
    items = [sink.get_nowait() for _ in range(5)]
    assert [x and (x[0], x[1] if x[0] == "event" else len(x[1])) for x in items] == [
        ("frames", 1), ("event", "a"), ("frames", 2), ("event", "b"), None], items
    print("LoopSink: a full buffer costs no more per batch and event than an empty one; "
          "frames and events in their order  OK")


def test_backend_drops_and_bad_sinks_counted():
    name = "hub-drops"
    peer = SimNode(name, "peer", 1000000, queue_depth=1000)
    hub = _hub(name, bus={"bitrate": 1000000},
               factory=lambda b: SimBackend(b, rx_buffer=20))

    class Slow(CollectSink):
        def frames(self, batch):
            time.sleep(0.05)   # a sink must not do this; the backend's buffer overflows
            super().frames(batch)

    class Broken:
        def frames(self, batch):
            raise RuntimeError("broken sink")

        def event(self, kind, data):
            raise RuntimeError("broken sink")

    slow, good = Slow(), CollectSink()
    hub.open_session("api", "s", "viewer", "", False, slow)
    hub.open_session("api", "x", "viewer", "", False, Broken())
    hub.open_session("api", "g", "viewer", "", False, good)
    for i in range(400):
        peer.send(0x10, bytes([i & 0xFF]))
    assert peer.wait(lambda p: len(p.sent) == 400, 10)
    assert _wait(lambda: hub.snapshot()["totals"]["rx"] + hub.snapshot()["totals"]["dropped"]
                 == 400, 10), hub.snapshot()["totals"]
    totals = hub.snapshot()["totals"]
    assert totals["dropped"] > 0, totals
    assert len(good.all_frames()) == totals["rx"], "the broken sink hurt nobody"
    hub.stop()
    SimBus.discard(name)
    print(f"loss: the backend's drops are in the totals ({totals['dropped']} of 400 behind a "
          "slow sink); a sink that raises is logged, the others go on  OK")


def test_ring_buffer():
    name = "hub-ring"
    peer = SimNode(name, "peer", 1000000, queue_depth=2000)
    hub = _hub(name, bus={"bitrate": 1000000}, record={"ring_frames": 1000})
    for i in range(1500):
        peer.send(0x200 + (i % 3), i.to_bytes(2, "little"))
    assert _wait(lambda: hub.snapshot()["ring"]["last_seq"] == 1500, 10)
    ring = hub.snapshot()["ring"]
    assert ring == {"frames": 1000, "first_seq": 501, "last_seq": 1500, "size": 1000}, ring
    assert [f.seq for f in hub.recent(0, 10)] == list(range(501, 511))
    assert [f.seq for f in hub.recent(1490, 100)] == list(range(1491, 1501))
    assert [f.seq for f in hub.recent(700, 3)] == [701, 702, 703]
    assert hub.recent(1500) == [] and hub.recent(0, 0) == []
    assert int.from_bytes(hub.recent(1499)[0].data, "little") == 1499
    hub.stop()
    SimBus.discard(name)
    print("ring buffer: the last ring_frames frames; recent(after_seq, limit) oldest first  OK")


def test_statistics_and_ids():
    hub_mod.STEADY_MIN_NS = 1_000_000_000      # (10 s in use)
    name = "hub-stats"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name)
    # (paced on perf_counter: Windows' monotonic clock of Python 3.12 and older moves in
    # 15.6 ms steps, too coarse to sleep to the next 20 ms beat by)
    t0 = time.perf_counter()
    n = 0

    def steady_s() -> float:   # (0x010's steady run so far, as the hub counts it)
        row = hub.ids(only=(0x10,))
        return row[0]["steady_s"] if row else 0.0

    def steady_enough() -> bool:   # (every frame sent taken first: the last may start anew)
        return steady_s() >= 1.2 and _wait(
            lambda: hub.snapshot()["totals"]["rx"] == n + n // 5, 5) and steady_s() >= 1.2
    # 20 ms apart for 1.6 s, and on until 0x010 has come steadily for 1.2 s (15 s at
    # most): a loaded runner that holds this thread for over 3 periods starts the steady
    # run again (Windows CI), and only a run of STEADY_MIN_NS can time out
    while time.perf_counter() - t0 < 1.6 or (not steady_enough()
                                             and time.perf_counter() - t0 < 15):
        peer.send(0x10, bytes([n & 0xFF]) * 8)
        n += 1
        if n % 5 == 0:
            peer.send(0x18FF0000 | CAN_EFF_FLAG, b"\xAA")
        time.sleep(0.02 - (time.perf_counter() - t0) % 0.02)
    assert _wait(lambda: hub.snapshot()["totals"]["rx"] == n + n // 5, 5)
    time.sleep(1.1)   # (rates are taken once a second)
    snap = hub.snapshot()
    ids = {row["id"]: row for row in hub.ids()}
    row = ids["010"]
    assert row["count"] == n and row["data"] == bytes([(n - 1) & 0xFF]).hex() * 8, row
    assert 15 <= row["period_avg_ms"] <= 40, row   # (20 ms; Windows' timers are coarse)
    assert row["period_min_ms"] <= row["period_avg_ms"] <= row["period_max_ms"]
    assert row["timeout"], ("nothing for > 3x the period, after a steady run of "
                            f"{row['steady_s']:.2f} s", row)
    assert row["steady_s"] >= 1.0, row
    assert ids["18FF0000x"]["count"] == n // 5
    assert snap["totals"]["rx"] == n + n // 5 and snap["totals"]["tx"] == 0
    assert snap["totals"]["rx_bytes"] == 8 * n + n // 5 and snap["totals"]["tx_bytes"] == 0
    assert hub.fd_on() is False
    # while it ran, about 50 frames/s of 135 bits at 125 kbit/s: ~5 % load
    peer.send(0x10, bytes(8))
    assert _wait(lambda: hub.snapshot()["rates"]["rx_fps"] >= 0, 2)
    hub.stop()
    SimBus.discard(name)
    hub_mod.STEADY_MIN_NS = 10_000_000_000
    print(f"statistics: totals, the per-identifier table (count, last data, period "
          f"{row['period_avg_ms']:.1f} ms, timeout flag)  OK")


def test_only_steady_ids_go_silent():
    """A request's answers or a short test run stop without anything going missing: an
    identifier counts as silent only after it came steadily for STEADY_MIN_NS."""
    hub_mod.STEADY_MIN_NS = 1_000_000_000
    name = "hub-steady"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name)
    # steady, until the hub counted every frame sent and has them as one steady run of 1 s
    # (a loaded machine's gap of more than 3 average periods starts a new run: it goes on)
    sent, end = 0, time.monotonic() + 20
    while True:
        peer.send(0x123, b"\x01")
        sent += 1
        time.sleep(0.02)
        row = hub.ids([0x123])
        if row and row[0]["count"] == sent and row[0]["steady_s"] >= 1.0:
            break
        assert time.monotonic() < end, f"0x123 never steady for 1 s: {row}"
    for _ in range(30):                             # answers for 0.3 s ...
        peer.send(0x7E8, b"\x06\x41")
        time.sleep(0.01)
    time.sleep(0.6)
    peer.send(0x7E8, b"\x06\x41")                 # ... and one more after a pause
    time.sleep(0.15)
    for _ in range(20):                             # a short run of its own
        peer.send(0x7DF, b"\x02")
        time.sleep(0.01)
    time.sleep(1.0)
    rows = {r["id"]: r for r in hub.ids()}
    assert rows["123"]["timeout"] and rows["123"]["steady_s"] >= 1.0, rows["123"]
    assert not rows["7E8"]["timeout"] and rows["7E8"]["steady_s"] == 0, rows["7E8"]
    assert not rows["7DF"]["timeout"] and rows["7DF"]["steady_s"] < 1.0, rows["7DF"]
    hub.stop()
    SimBus.discard(name)
    hub_mod.STEADY_MIN_NS = 10_000_000_000
    print("identifiers: only one that came steadily goes silent (not a request's answers, "
          "not a short run)  OK")


def test_recovered_from_error_passive():
    """kvaser_usb with a Leaf v3 reports the way into error passive but not the way out,
    and no counters: enough clean traffic since the last error frame tells it."""
    from ser2netweb.can.backend import LinkInfo
    from ser2netweb.can.hub import recovered
    passive = LinkInfo(state="error-passive", up=True, detail={"x": 1})
    assert recovered(passive, 127, 5, True) is passive, "TEC could still be 128"
    assert recovered(passive, 500, 0, True) is passive, "REC could still be above 127"
    assert recovered(passive, 500, 5, False) is passive, "bus errors not reported: unknown"
    active = recovered(passive, 128, 1, True)
    assert active.state == "error-active" and active.detail == {
        "x": 1, "reported_state": "error-passive"}, active
    counted = LinkInfo(state="error-passive", tec=130, rec=0)
    assert recovered(counted, 500, 500, True) is counted, "counters known: they decide"
    warning = LinkInfo(state="error-warning")
    assert recovered(warning, 32, 31, True) is warning
    assert recovered(warning, 32, 32, True).state == "error-active"
    for state in ("bus-off", "error-active", "stopped", "unknown"):
        link = LinkInfo(state=state)
        assert recovered(link, 10_000, 10_000, True) is link, state
    hub = _hub("hub-fit", start=False)
    hub._link = LinkInfo(state="error-passive")
    hub._note_error_frame(None, (0, 0))       # a "restarted" frame's 0 / 0, still passive
    assert hub._link.tec is None and hub._link.rec is None, hub._link
    hub._note_error_frame("error-active", (0, 0))
    assert (hub._link.tec, hub._link.rec) == (0, 0), hub._link
    print("link state: error passive / warning without counters is over after 128 / 32 "
          "acknowledged frames of its own and a received one since the last error  OK")


def test_load_percent():
    name = "hub-load"
    peer = SimNode(name, "peer", RATE, queue_depth=5000)
    hub = _hub(name)
    for _ in range(2500):   # about 2.7 s of frames back to back
        peer.send(0x20, bytes(8))
    time.sleep(2.3)
    load = hub.snapshot()["rates"]["load_percent"]
    fps = hub.snapshot()["rates"]["rx_fps"]
    assert 70 <= load <= 100, (load, fps)
    peer.flush()
    hub.stop()
    SimBus.discard(name)
    print(f"bus load: a saturated bus measures {load:.0f} % ({fps:.0f} frames/s)  OK")


def test_adapter_missing_and_back():
    name = "hub-missing"
    SimBus.get(name).set_present(False)
    hub = _hub(name, start=False)
    hub.start()
    assert _wait(lambda: hub.state == "adapter-missing", 3), hub.state
    assert "unplugged" in hub.snapshot()["error"]
    sink = CollectSink()
    s = hub.open_session("web", "a", "operator", "", True, sink)
    assert hub.submit(s, [_req(0x1)]) == ["stopped"]
    SimBus.get(name).set_present(True)
    assert _wait(lambda: hub.state == "running", 3), hub.state
    peer = SimNode(name, "peer", RATE)
    assert hub.submit(s, [_req(0x2, b"\x02")]) == ["queued"]
    assert peer.wait(lambda p: len(p.frames()) == 1, 3)
    # unplugged while running: the session stays, frames flow again once it is back
    SimBus.get(name).set_present(False)
    assert _wait(lambda: hub.state == "adapter-missing", 3), hub.state
    assert sink.wait(lambda k: any(d["state"] == "adapter-missing" for d in k.of_kind("state")))
    link = hub.snapshot()["link"]   # what the gone adapter said no longer shows
    assert link["state"] == "unknown" and not link["up"] and link["tec"] is None, link
    SimBus.get(name).set_present(True)
    assert _wait(lambda: hub.state == "running", 3)
    peer.send(0x3, b"\x03")
    assert sink.wait(lambda k: any(f.can_id == 0x3 for f in k.all_frames()), 3)
    hub.stop()
    SimBus.discard(name)
    print("adapter missing: looked for again every reopen_s, `stopped` refusals meanwhile, "
          "sessions survive an unplug, `state` events  OK")


def test_reopen_now_and_managed_setup():
    name = "hub-reopen"
    SimBus.get(name).set_present(False)
    hub = _hub(name, start=False)
    hub.reopen_s = 60.0   # (its own retry is far away: only reopen() can bring it back soon)
    hub.start()
    assert _wait(lambda: hub.state == "adapter-missing", 3), hub.state
    SimBus.get(name).set_present(True)
    t0 = time.monotonic()
    hub.reopen()
    assert _wait(lambda: hub.state == "running", 3) and time.monotonic() - t0 < 3
    hub.reopen()   # running: nothing to do
    assert not hub._reopen.is_set()
    hub.stop()
    SimBus.discard(name)

    class Unset(SimBackend):
        """A USB adapter plugged in again: down, no bit timing until it is set up."""
        applied = []

        def link_info(self):
            info = super().link_info()
            if not Unset.applied:
                info.up, info.settings = False, None
                info.detail["kind"] = "can"
            return info

        def apply(self, settings):
            Unset.applied.append(settings.bitrate)
            super().apply(settings)

    name = "hub-unset"
    hub = _hub(name, factory=lambda b: Unset(b))
    assert Unset.applied == [RATE], Unset.applied
    snap = hub.snapshot()
    assert snap["link"]["up"] and not snap["settings"]["warning"] and not snap["error"], snap
    hub.stop()
    SimBus.discard(name)
    print("re-open: reopen() looks for a missing adapter at once (a no-op while open); a "
          "managed adapter that is down or unconfigured is set up with the wanted settings  OK")


def test_test_modes_and_tdc():
    """The driver-test modes and TDC through the hub: settings_differ sees them (a TDC mode
    left to the driver, a tdcv measured in auto mode, off on an adapter without TDC: no
    difference), settings_set applies them and an adapter that lacks one refuses it with
    the reason (not kept as wanted), a raw DLC is sent only while cc-len8-dlc is on."""
    from ser2netweb.can.backend import BusSettings, NotSupported
    from ser2netweb.can.frame import F_RAW_DLC_SHIFT, raw_dlc
    differ = hub_mod.settings_differ
    fd = dict(fd=True, data_bitrate=2000000)
    for wanted, actual, want in (
            (BusSettings(loopback=True), BusSettings(), True),
            (BusSettings(), BusSettings(presume_ack=True), True),
            (BusSettings(cc_len8_dlc=True), BusSettings(cc_len8_dlc=True), False),
            (BusSettings(triple_sampling=True), BusSettings(), True),
            (BusSettings(), BusSettings(triple_sampling=True), False),   # (adapter's choice)
            (BusSettings(**fd, fd_non_iso=True), BusSettings(**fd), True),
            (BusSettings(fd_non_iso=True), BusSettings(), False),   # (classic: not compared)
            (BusSettings(**fd), BusSettings(**fd, tdc_mode="auto", tdco=30), False),
            (BusSettings(**fd, tdc_mode="auto", tdco=30), BusSettings(**fd, tdc_mode="auto",
                                                                      tdco=30), False),
            (BusSettings(**fd, tdc_mode="auto", tdco=30), BusSettings(**fd, tdc_mode="auto",
                                                                      tdco=31), True),
            (BusSettings(**fd, tdc_mode="auto", tdco=30), BusSettings(**fd, tdc_mode="off"),
             True),
            (BusSettings(**fd, tdc_mode="manual", tdcv=9, tdco=30),
             BusSettings(**fd, tdc_mode="manual", tdcv=8, tdco=30), True),
            (BusSettings(**fd, tdc_mode="off"), BusSettings(**fd), False),
            (BusSettings(**fd, tdc_mode="off"), BusSettings(**fd, tdc_mode="auto", tdco=3),
             True)):
        assert differ(wanted, actual) is want, (wanted, actual, want)
    assert "loopback" in hub_mod._short(BusSettings(loopback=True))
    assert "non-ISO, TDC manual" in hub_mod._short(BusSettings(**fd, fd_non_iso=True,
                                                               tdc_mode="manual"))

    # applied live on the simulated adapter; read back
    name = "hub-modes"
    hub = _hub(name, bus={"fd": True, "data_bitrate": 1000000})
    peer = SimNode(name, "peer", RATE, fd=True, data_bitrate=1000000, cc_len8_dlc=True)
    admin = hub.open_session("api", "root", "admin", "", True, CollectSink())
    s = hub.open_session("api", "op", "operator", "", True, CollectSink())
    hub.submit(s, [TxRequest(1, 0x100, 12 << F_RAW_DLC_SHIFT, 8, bytes(8), 0, 0)])
    assert s.sink.wait(lambda k: k.of_kind("tx"), 3)
    assert s.sink.of_kind("tx")[0]["result"] == "raw-dlc-off", s.sink.of_kind("tx")
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=False,
                                                 berr_reporting=False, fd=True,
                                                 data_bitrate=1000000, cc_len8_dlc=True,
                                                 tdc_mode="auto", tdco=12))
    assert result["ok"] and not result["differs"], result
    assert result["actual"]["cc_len8_dlc"] and result["actual"]["tdc_mode"] == "auto", result
    hub.submit(s, [TxRequest(2, 0x101, 12 << F_RAW_DLC_SHIFT, 8, bytes(8), 0, 0)])
    assert s.sink.wait(lambda k: len(k.of_kind("tx")) == 2, 3)
    assert s.sink.of_kind("tx")[1]["result"] == "sent", s.sink.of_kind("tx")
    assert peer.wait(lambda n: any(raw_dlc(f.flags) == 12 for f in n.frames()), 3)
    snap = hub.snapshot()
    assert snap["settings"]["actual"]["tdco"] == 12 and "tdc-manual" in snap["adapter"]["caps"]
    hub.stop()
    peer.close()
    SimBus.discard(name)

    # an adapter that lacks a mode: refused with the reason, not kept as wanted
    class NoLoopback(SimBackend):
        def apply(self, settings):
            if settings.loopback:
                raise NotSupported("The adapter can't do loopback mode.")
            super().apply(settings)

    name = "hub-noloop"
    hub = _hub(name, factory=lambda b: NoLoopback(b))
    admin = hub.open_session("api", "root", "admin", "", True, CollectSink())
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=False,
                                                 loopback=True))
    assert not result["ok"] and "loopback mode" in result["warning"], result
    assert result["wanted"]["loopback"] is False and not result["differs"], result
    hub.stop()
    SimBus.discard(name)
    print("test modes and TDC: compared as the adapter runs them, applied live and read "
          "back, refused with the reason where the adapter lacks one; a raw DLC only with "
          "cc-len8-dlc on (raw-dlc-off)  OK")


def test_stop_and_update():
    name = "hub-stop"
    hub = _hub(name)
    sink = CollectSink()
    hub.open_session("web", "a", "viewer", "", False, sink)
    cfg = _cfg(name, tx={"window": 2, "rate_limit": 10})
    assert hub.update(cfg) is True and hub.bus.tx.window == 2
    assert hub.snapshot()["tx"]["window"] == 2
    assert hub.update(_cfg(name, bus={"bitrate": 250000})) is False
    other = _cfg(name)
    other.adapter.channel = "elsewhere"
    assert hub.update(other) is False
    assert hub.update(_cfg(name, record={"ring_frames": 5000})) is False
    t0 = time.monotonic()
    hub.stop(timeout=3.0)
    assert time.monotonic() - t0 < 3.0
    assert sink.of_kind("closed") == [{"reason": "stopped"}]
    assert hub.state == "stopped" and not hub.sessions()
    assert not [t for t in threading.enumerate() if t.name.startswith("can-")
                and t.name.endswith("-" + name)]
    SimBus.discard(name)
    print("stop() closes the sessions (`closed`), ends the threads; update() live for the "
          "transmit policy, False for adapter / bus / record changes  OK")


def test_snapshot_keys():
    name = "hub-snap"
    hub = _hub(name)
    s = hub.open_session("api", "a", "operator", "10.0.0.1:1", True, CollectSink())
    snap = hub.snapshot()
    json.dumps(snap)
    for key in ("id", "name", "state", "error", "adapter", "link", "settings", "rates",
                "totals", "tx", "sessions", "locks", "periodic", "ring", "since"):
        assert key in snap, key
    assert set(snap["adapter"]) == {"name", "hardware", "caps"}
    assert {"state", "up", "tec", "rec", "restarts", "bus_errors"} <= set(snap["link"])
    assert {"wanted", "actual", "differs"} <= set(snap["settings"])
    assert set(snap["rates"]) == {"rx_fps", "tx_fps", "err_fps", "load_percent"}
    assert {"rx", "tx", "errors", "dropped"} <= set(snap["totals"])
    assert {"enabled", "queued", "in_flight", "stuck", "stuck_since", "stuck_frame",
            "window"} <= set(snap["tx"])
    assert {"frames", "first_seq", "last_seq"} <= set(snap["ring"])
    row = snap["sessions"][0]
    assert row["id"] == s.id and row["peer"] == "10.0.0.1:1"
    assert {"kind", "user", "role", "may_tx", "rx_frames", "rx_lost", "tx_ok"} <= set(row)
    assert snap["settings"]["differs"] is False and snap["settings"]["actual"]["bitrate"] == RATE
    hub.stop()
    SimBus.discard(name)
    print("snapshot(): the stable keys of the contract, JSON-ready  OK")


def test_default_factory():
    cfg = _cfg("hub-factory")
    backend = make_backend(cfg, LOG.info)
    assert isinstance(backend, SimBackend) and backend.confirms_tx
    print("make_backend(): \"sim\" is the simulated bus  OK")


def test_identify():
    blinks, audits = [], []

    class Blinking(SimBackend):
        def identify(self, seconds):
            blinks.append(seconds)

    class Refusing(SimBackend):
        def identify(self, seconds):
            raise NotPermitted("Blinking the LED of can0 needs the ser2netweb helper.")

    def refused(hub, s, seconds, code):
        try:
            hub.identify(s, seconds)
        except HubError as e:
            assert e.code == code, (code, e.code, e.detail)
            return e.detail
        raise AssertionError(f"identify({seconds}) was not refused ({code})")

    hub = _hub("hub-blink", factory=Blinking, audit=lambda *a: audits.append(a))
    op = hub.open_session("api", "ann", "operator", "10.0.0.1:5000", True, CollectSink())
    viewer = hub.open_session("api", "vic", "viewer", "", False, CollectSink())
    assert hub.identify(op) == {"ok": True, "seconds": 5} and hub.identify(op, 60)["ok"]
    assert blinks == [5, 60], blinks
    assert ("ann", "can_identify", "the adapter's LED blinks for 60 s", "10.0.0.1:5000") in \
        audits, audits
    refused(hub, viewer, 5, "not-allowed")
    for bad in (0, 61, True, "5"):
        refused(hub, op, bad, "bad-request")
    assert blinks == [5, 60], "nothing more blinked"
    hub.stop()
    SimBus.discard("hub-blink")
    for factory, code, text in ((None, "not-supported", "no LED"),
                                (Refusing, "not-permitted", "needs the ser2netweb helper")):
        hub = _hub("hub-noblink", factory=factory)
        s = hub.open_session("api", "ann", "admin", "", True, CollectSink())
        assert text in refused(hub, s, 5, code)
        hub.stop()
        SimBus.discard("hub-noblink")
    print("identify: an adapter that can blinks (operators, 1 to 60 s, audited); a viewer, a "
          "bad time, an adapter without an LED and a missing helper are refused  OK")


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _logger(name):
    """A logger of its own that keeps every record."""
    log = logging.getLogger(f"test_can_hub.{name}")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    records = _Records()
    log.handlers = [records]
    return log, records.records


def _opened(records):
    return [r.getMessage() for r in records
            if r.levelno == logging.INFO and r.getMessage().endswith(" open")]


class _DownAtOnce(SimBackend):
    """A SocketCAN interface that is down: it opens, then the first recv() says ENETDOWN."""
    opens = 0
    down = True

    def open(self):
        _DownAtOnce.opens += 1
        super().open()

    def recv(self, timeout):
        if _DownAtOnce.down:
            raise AdapterMissing("The network interface sim went down.")
        return super().recv(timeout)


def test_adapter_that_fails_right_after_opening():
    name = "hub-down-at-once"
    _DownAtOnce.opens, _DownAtOnce.down = 0, True
    log, records = _logger("quick")
    hub = CanHub(_cfg(name), log=log, backend_factory=lambda b: _DownAtOnce(b))
    hub.reopen_s = 0.2
    hub.start()
    time.sleep(1.0)
    opens = _DownAtOnce.opens
    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert opens <= 8, f"opened {opens} times in 1 s"
    assert len(warnings) == 1 and "went down" in warnings[0] and "every 0.2 s" in warnings[0], \
        warnings
    assert len(_opened(records)) == 1, "one 'open' line, not one per try"
    assert _wait(lambda: hub.state == "adapter-missing", 1), hub.state
    _DownAtOnce.down = False   # (the interface is set up)
    assert _wait(lambda: hub.state == "running", 2), hub.state
    time.sleep(hub_mod.QUICK_FAIL_S + 0.3)
    assert hub.state == "running"
    opened = _opened(records)
    assert len(opened) == 2, opened   # the first try, and once it stays open
    hub.stop()
    SimBus.discard(name)
    print(f"an adapter that fails right after it opens: looked for every reopen_s ({opens} "
          "tries in 1 s), told once, and told again when it stays open  OK")


class _Chokes(SimBackend):
    """A driver that can't even put these settings into its request (struct.error from a
    netlink message): no BackendError."""

    def apply(self, settings):
        if settings.sjw > 0xFFFFFFFF:
            raise struct.error("'I' format requires 0 <= number <= 4294967295")
        super().apply(settings)


class _BadAttach(SimBackend):
    """Its first ones break the hub's set-up of an opened adapter (a bug, say)."""
    fail = True
    closed = 0

    @property
    def confirms_tx(self):
        if _BadAttach.fail:
            raise RuntimeError("a bug in the set-up")
        return True

    def close(self):
        _BadAttach.closed += 1
        super().close()


def _reader_alive(hub):
    return any(t.name.startswith("can-rx-") and t.is_alive() for t in hub._threads)


def test_the_reader_survives_what_it_does_not_expect():
    name = "hub-chokes"
    hub = _hub(name, factory=lambda b: _Chokes(b))
    admin = hub.open_session("api", "root", "admin", "", True, CollectSink())
    result = hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=False,
                                                 berr_reporting=False, sjw=2**32))
    assert not result["ok"] and "struct.error" in result["warning"], result
    assert result["wanted"]["sjw"] == 0, "the settings it chokes on don't stay wanted"
    # unplugged and back: it is set up with the wanted settings again, the reader goes on
    SimBus.get(name).set_present(False)
    assert _wait(lambda: hub.state == "adapter-missing", 3), hub.state
    SimBus.get(name).set_present(True)
    assert _wait(lambda: hub.state == "running", 3), hub.state
    assert _reader_alive(hub)
    hub.stop()
    SimBus.discard(name)
    name = "hub-bad-attach"
    _BadAttach.fail, _BadAttach.closed = True, 0
    hub = _hub(name, factory=lambda b: _BadAttach(b), start=False)
    hub.start()
    assert _wait(lambda: hub.state == "error" and _BadAttach.closed >= 2, 3), hub.snapshot()
    assert "a bug in the set-up" in hub.snapshot()["error"] and _reader_alive(hub)
    _BadAttach.fail = False
    assert _wait(lambda: hub.state == "running", 3), hub.state
    hub.stop()
    SimBus.discard(name)
    print("the reader goes on: settings an adapter's driver chokes on are a warning (not "
          "kept), a failing set-up of an opened adapter closes it and is tried again  OK")


def test_tx_clean():
    """(3.12.0) What the scheduler's burst rule reads of the hub (tx_clean()): its own
    frames acknowledged since the last error frame; a frame nobody acknowledges brings
    error frames, which start the count again."""
    name = "hub-tx-clean"
    hub = _hub(name, bus={"berr_reporting": True})
    sink = CollectSink()
    s = hub.open_session("api", "u", "operator", "", True, sink)
    hub.submit(s, [_req(0x100, b"\x01", ref=1)])
    assert _wait(lambda: hub._stats.errors > 0, 5), "error frames while nobody acknowledges"
    assert hub.tx_clean() == 0, hub.tx_clean()
    peer = SimNode(name, "peer", RATE)
    assert sink.wait(lambda k: len(k.of_kind("tx")) == 1, 5), "acknowledged once a peer is on"
    clean = hub.tx_clean()
    hub.submit(s, [_req(0x101 + i, b"\x02", ref=i + 2) for i in range(5)])
    assert _wait(lambda: hub.tx_clean() >= clean + 5, 5), (clean, hub.tx_clean())
    hub.stop()
    peer.close()
    SimBus.discard(name)
    print("tx_clean: own frames acknowledged since the last error frame (0 while nobody "
          "acknowledges)  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_fan_out_filters_and_sequence()
    test_own_echoes()
    test_send_audit_of_a_session_that_ends()
    test_send_audit_while_a_session_ends()
    test_session_on_a_stopped_hub()
    test_loop_sink_bounds_and_order()
    test_loop_sink_full_costs_no_more()
    test_backend_drops_and_bad_sinks_counted()
    test_ring_buffer()
    test_statistics_and_ids()
    test_only_steady_ids_go_silent()
    test_recovered_from_error_passive()
    test_load_percent()
    test_adapter_missing_and_back()
    test_reopen_now_and_managed_setup()
    test_test_modes_and_tdc()
    test_stop_and_update()
    test_snapshot_keys()
    test_default_factory()
    test_identify()
    test_adapter_that_fails_right_after_opening()
    test_the_reader_survives_what_it_does_not_expect()
    test_tx_clean()
    print("\nPASS: the CAN hub")


if __name__ == "__main__":
    main()
