"""The CAN side of the traffic history (ser2netweb/can/history.py) and the replay of it into
the bus (ser2netweb/can/history_replay.py), on the simulated bus with a real history store
in a temporary folder.

Checked:
  * sessions of every kind (web, api, native, socketcand, slcan, cannelloni, pcap, mqtt,
    job, tool): SESSION_OPEN with kind, user, role, peer, may_tx and the hub's own number,
    SESSION_CLOSE with the reason and the counters (frames in / out, refused, expired,
    failed, the refusal codes); Session.history_sid is the history's number;
  * frames: every received frame a CAN_RX record (sid 0, id, flags, data); every frame a
    session sent a CAN_TX record of that session: "ok" (the echo, F_TX), "refused"
    (id-not-allowed, a viewer), "expired" (nobody acknowledged it in time), "failed" (in
    flight when the queue was flushed);
  * loss: frames the feed's queue had no room for are taken from the ring while it has them
    (none missing), the rest is a GAP record with the count and the sequence numbers
    (recorded + lost = every frame), also at the end of a burst; frames the adapter dropped
    are a GAP "adapter-dropped"; frames the history's memory budget has no room for are
    held and offered again in smaller parts, not lost; a session already open when the
    history comes on is opened in it late;
  * LINE_EVENTs: bus-start / bus-stop, adapter, bus-state (error-passive with nobody to
    acknowledge, bus-off on a bit-rate mismatch), bus-restarted, settings (by whom), locks
    taken, released and expired, flush, replay-start / replay-end, restbus-start (the
    hub's record_audit);
  * replay from the history: a time range sent again equals the recorded frames (rx and
    the sessions' tx, in order, at a speed factor; as fast as possible); one session's own
    frames only; error frames and frames that never reached the bus are not sent; the
    replay's own frames are recorded too (job session, replay-start / replay-end with source
    history) and never played again in a later loop; the same refusals as a file's replay
    (a viewer, somebody else's transmit lock, transmission off, listen-only; the lock taken
    while it runs ends it); bad settings refused; the preview counts what would go;
  * on vcan (Linux, inside a netns with vcan0): frames another program sends are recorded,
    and a replay of their range puts the same frames on vcan0 again.

The CAN load test (many frames per second through a SocketCAN hub with the history on:
none missing unless a GAP says so, the hub's delivery latency, disk bytes, CPU, the
compression) is tests/test_can_history_load.py.

Pure Python on the simulated bus; the vcan part prints a SKIP line without vcan0 (set
SER2NETWEB_VCAN_TESTS=1 to fail instead). Run: python3 tests/test_can_history.py
"""
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ser2netweb import envvars
from ser2netweb.can.backend import BusSettings, RawRx
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import open_writer
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, F_TX, Frame, TxRequest
from ser2netweb.can.history import BusHistory, attach, tx_result
from ser2netweb.can.history_replay import (HistoryReplayJob, HistoryReplaySpec, parse_time,
                                           preview)
from ser2netweb.can.hub import CanHub, CollectSink
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.replay import ReplayJob
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.history import records as R
from ser2netweb.history.manager import Line
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

RATE = 125000
LOG = logging.getLogger("test_can_history")
OPT_IN = envvars.get("SER2NETWEB_VCAN_TESTS") == "1"
KINDS = ("web", "api", "native", "socketcand", "slcan", "cannelloni", "pcap", "mqtt", "job",
         "tool")


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class Rec:
    """A CAN line's history store in a temporary folder and the Line handle on it."""

    def __init__(self, key="c-hist00000001", pool=None):
        self.dir = tempfile.mkdtemp(prefix="s2n_can_hist_")
        self.key = key
        self.folder = os.path.join(self.dir, key)
        self.pool = pool or WriterPool(threads=1)
        self.store = HistoryStore(self.folder, key, limit=64 << 20, kind="can", pool=self.pool)
        self.line = Line(key)
        self.line.store = self.store
        self.feed = None   # (a hub's BusHistory: what it queued is handed over first)

    def flush(self):
        if self.feed is not None:
            assert self.feed.sync(5)
        self.store.flush().result(10)

    def reader(self):
        self.flush()
        return HistoryReader(self.folder)

    def events(self, **kw):
        return list(self.reader().iter_events(**kw))

    def line_events(self, what=None):
        return [e.attrs for e in self.events(types=["line_event"])
                if what is None or e.attrs.get("what") == what]

    def frames(self, **kw):
        return self.events(types=["can_rx", "can_tx"], **kw)

    def close(self):
        self.store.close()
        self.pool.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


def _cfg(name, **over):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False, "restart_ms": 100},
         "tx": {"enabled": True}}
    for k, v in over.items():
        d[k] = {**d.get(k, {}), **v}
    return CanBusConfig.from_dict(d)


class Bus:
    """A hub on a simulated bus, recording into a Rec."""

    def __init__(self, name, rec=None, **over):
        self.name = name
        SimBus.discard(name)
        self.rec = rec or Rec()
        self.hub = CanHub(_cfg(name, **over), log=LOG)
        self.rec.feed = attach(self.hub, self.rec.line, LOG)
        assert self.rec.feed is not None
        self.hub.start()
        assert _wait(lambda: self.hub.state == "running", 5), self.hub.snapshot()
        self.reg = JobRegistry(per_bus=8)

    def session(self, user="op", role="operator", kind="api", peer="10.0.0.9:4000"):
        sink = CollectSink()
        return self.hub.open_session(kind, user, role, peer, True, sink), sink

    def stop(self):
        self.reg.cancel_bus(self.hub.bus.id)
        for j in self.reg.jobs():
            j.wait(3)
        self.hub.stop()
        SimBus.discard(self.name)

    def close(self):
        self.stop()
        self.rec.close()


def _req(can_id, data=b"", ref=0, max_age_ns=0):
    return TxRequest(ref, can_id, 0, len(data), data, 0, max_age_ns)


def _results(sink):
    return [d["result"] for d in sink.of_kind("tx")]


# ---------------------------------------------------------------------------- sessions
def test_sessions_of_every_kind():
    bus = Bus("hist-sessions")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        sessions = []
        for i, kind in enumerate(KINDS):
            role = "viewer" if i % 3 == 0 else "operator"
            sink = CollectSink()
            s = bus.hub.open_session(kind, f"user{i}", role, f"10.0.0.{i + 1}:{1000 + i}",
                                     True, sink)
            sessions.append((s, sink))
        sender, ssink = sessions[1]
        assert bus.hub.submit(sender, [_req(0x120 + i, bytes([i])) for i in range(3)]) == \
            ["queued"] * 3
        assert ssink.wait(lambda k: len(k.of_kind("tx")) == 3, 5), ssink.of_kind("tx")
        peer.send(0x100, b"\x01")
        assert all(k.wait(lambda x: any(f.can_id == 0x100 for f in x.all_frames()), 5)
                   for _s, k in sessions)
        viewer = sessions[0][0]
        bus.hub.submit(viewer, [_req(0x130, b"\x05")])   # (refused: not-allowed)
        for s, _k in sessions:
            bus.hub.close_session(s, f"bye-{s.kind}")
        table = bus.rec.reader().session_table()
        assert len(table) == len(KINDS), table
        by_hub = {v["hub_session"]: v for v in table.values()}
        for i, (s, _k) in enumerate(sessions):
            row = by_hub[s.id]
            assert s.history_sid == row["sid"], (s, row)
            assert (row["kind"], row["user"], row["peer"]) == \
                (KINDS[i], f"user{i}", f"10.0.0.{i + 1}:{1000 + i}"), row
            assert row["role"] == ("viewer" if i % 3 == 0 else "operator")
            assert row["may_tx"] is (i % 3 != 0), row
            assert row.get("reason") == f"bye-{KINDS[i]}" and not row["open"], (i, row)
            assert row["frames_in"] >= 1, row
        assert by_hub[sender.id]["frames_out"] == 3
        assert by_hub[viewer.id]["refused"] == 1 and \
            by_hub[viewer.id]["refusals"] == {"not-allowed": 1}, by_hub[viewer.id]
    finally:
        peer.close()
        bus.close()
    print("sessions of every kind: SESSION_OPEN (kind, user, role, peer, may_tx, the hub's "
          "number), SESSION_CLOSE (reason, frames in / out, refusals)  OK")


# ---------------------------------------------------------------------------- frames
def test_rx_and_tx_records_with_results():
    bus = Bus("hist-tx", tx={"allow_ids": "100-1FF", "window": 4})
    peer = SimNode(bus.name, "peer", RATE)
    try:
        s, sink = bus.session("alice")
        v, vsink = bus.session("victor", role="viewer")
        admin, _a = bus.session("root", role="admin")
        peer.send(0x321, b"\xab\xcd")
        peer.send(0x18DAF110 | CAN_EFF_FLAG, b"\x02\x10\x01")
        bus.hub.submit(s, [_req(0x123, b"\x01\x02", ref=1), _req(0x7FF, b"\x09", ref=2)])
        bus.hub.submit(v, [_req(0x124, b"\x03", ref=3)])
        assert sink.wait(lambda k: len(k.of_kind("tx")) == 2, 5)
        assert vsink.wait(lambda k: len(k.of_kind("tx")) == 1, 5)
        assert sorted(_results(sink)) == ["id-not-allowed", "sent"], _results(sink)
        assert peer.wait(lambda p: len(p.sent) == 2, 5), peer.sent
        # nobody acknowledges: what is in flight is retried, what waits behind it expires
        peer.set_online(False)
        bus.hub.submit(s, [_req(0x150 + i, bytes([i]), ref=10 + i, max_age_ns=300_000_000)
                           for i in range(6)])
        assert sink.wait(lambda k: _results(k).count("expired") == 2, 5), _results(sink)
        assert bus.hub.flush(admin)["flushed"] >= 4
        assert sink.wait(lambda k: _results(k).count("flushed") == 4, 5), _results(sink)
        peer.set_online(True)
        bus.hub.close_session(s, "done")
        events = bus.rec.frames()
        rx = [e for e in events if e.type == R.CAN_RX and not e.can_id & CAN_ERR_FLAG]
        assert [(e.sid, e.can_id, e.data) for e in rx] == [
            (0, 0x321, b"\xab\xcd"), (0, 0x18DAF110 | CAN_EFF_FLAG, b"\x02\x10\x01")], rx
        tx = [e for e in events if e.type == R.CAN_TX]
        ok = [e for e in tx if e.can_result == "ok"]
        assert [(e.sid, e.can_id, e.data) for e in ok] == [(s.history_sid, 0x123, b"\x01\x02")]
        assert ok[0].can_flags & F_TX, "the echo of a transmission"
        refused = sorted((e.sid, e.can_id) for e in tx if e.can_result == "refused")
        assert refused == sorted([(s.history_sid, 0x7FF), (v.history_sid, 0x124)]), refused
        assert sorted(e.can_id for e in tx if e.can_result == "expired") == [0x154, 0x155]
        assert sorted(e.can_id for e in tx if e.can_result == "failed") == \
            [0x150, 0x151, 0x152, 0x153]
        assert all(e.sid == s.history_sid for e in tx if e.can_result in ("expired", "failed"))
        closed = bus.rec.reader().session_table()[s.history_sid]
        assert (closed["frames_out"], closed["expired"], closed["failed"],
                closed["refusals"]) == (1, 2, 4, {"id-not-allowed": 1}), closed
        flush = bus.rec.line_events("flush")
        assert flush and flush[0]["user"] == "root" and flush[0]["flushed"] >= 4, flush
        states = [e["state"] for e in bus.rec.line_events("bus-state")]
        assert states[0] == "error-active" and "error-passive" in states, states
        assert {tx_result(r) for r in ("sent", "expired", "failed", "flushed", "locked")} == \
            {"ok", "expired", "failed", "refused"}
    finally:
        peer.close()
        bus.close()
    print("frames: CAN_RX for what came, CAN_TX of the session with ok / refused / expired / "
          "failed, the error-passive state with nobody to acknowledge  OK")


# ---------------------------------------------------------------------------- loss
class GatedLine:
    """A Line whose first offer_can_rx waits until `gate` is set (a writer far behind), and
    which refuses offers bigger than `most` frames (a crowded memory budget)."""

    def __init__(self, line, most=1 << 30):
        self.inner = line
        self.gate = threading.Event()
        self.waiting = threading.Event()
        self.most = most
        self.offers: list[int] = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def offer_can_rx(self, frames):
        self.offers.append(len(frames))
        if not self.gate.is_set():
            self.waiting.set()
            self.gate.wait(10)
        if len(frames) > self.most:
            return False
        return self.inner.offer_can_rx(frames)


def _raws(start, count, can_id=0x100):
    return [RawRx(1_800_000_000_000_000_000 + (start + i) * 1000, 0, can_id, 0, 4,
                  (start + i).to_bytes(4, "little"), False, 0) for i in range(count)]


def _counters(rec):
    return [int.from_bytes(e.data, "little") for e in rec.frames() if e.type == R.CAN_RX]


def test_gap_when_the_queue_overflows():
    # the ring has the frames: none missing
    rec = Rec()
    hub = CanHub(_cfg("hist-gap", record={"ring_frames": 1000}), log=LOG)
    gated = GatedLine(rec.line)
    feed = BusHistory(hub, gated, queue_frames=100)
    hub.history = feed
    feed.start()
    try:
        hub._handle(_raws(0, 10))
        assert gated.waiting.wait(5)
        for b in range(1, 40):
            hub._handle(_raws(b * 10, 10))
        assert feed._dropped == 290, feed._dropped
        gated.gate.set()
        assert _wait(lambda: feed.recorded == 400, 10), feed.describe()
        hub._handle(_raws(400, 5))
        assert _wait(lambda: feed.recorded == 405, 5), feed.describe()
        assert _counters(rec) == list(range(405))
        assert feed.lost == 0 and feed.recovered == 290, feed.describe()
        assert not rec.events(types=["gap"])
    finally:
        feed.stop()
        rec.close()
    # the ring no longer has them: a GAP with the count and the sequence numbers
    rec = Rec()
    hub = CanHub(_cfg("hist-gap2", record={"ring_frames": 50}), log=LOG)
    gated = GatedLine(rec.line)
    feed = BusHistory(hub, gated, queue_frames=100)
    hub.history = feed
    feed.start()
    try:
        hub._handle(_raws(0, 10))
        assert gated.waiting.wait(5)
        for b in range(1, 40):
            hub._handle(_raws(b * 10, 10))
        gated.gate.set()
        # (a burst that ends there: found when the queue is empty, up to the newest frame)
        assert _wait(lambda: feed.recorded + feed.lost == 400, 10), feed.describe()
        gaps = [e.attrs for e in rec.events(types=["gap"])]
        assert gaps == [{"why": "hub-queue-full", "frames": 240, "first_seq": 111,
                         "last_seq": 350}], gaps
        got = _counters(rec)
        assert got == list(range(110)) + list(range(350, 400)), (len(got), got[100:120])
        assert feed.recorded == 160 and feed.lost == 240 and feed.recovered == 50
        # a gap in the middle (a batch after it tells), and drops below the hub
        gated.gate.clear()
        gated.waiting.clear()
        hub._handle(_raws(400, 10))
        assert gated.waiting.wait(5)
        for b in range(41, 70):
            hub._handle(_raws(b * 10, 10))
        gated.gate.set()
        assert _wait(lambda: feed._queued == 0, 5)
        hub._handle(_raws(700, 10))
        assert _wait(lambda: feed.recorded + feed.lost == 710, 10), feed.describe()
        hub._handle([RawRx(1_800_000_000_000_000_000, 0, 0x101, 0, 1, b"x", False, 7)])
        assert _wait(lambda: any(g.attrs.get("why") == "adapter-dropped"
                                 for g in rec.events(types=["gap"])), 5)
        gaps = [e.attrs for e in rec.events(types=["gap"])]
        assert gaps[-1] == {"why": "adapter-dropped", "frames": 7}, gaps
        middle = gaps[1]
        assert middle["why"] == "hub-queue-full" and middle["first_seq"] == 511, gaps
        assert sum(g["frames"] for g in gaps[:-1]) + feed.recorded == 711, (gaps, feed.describe())
    finally:
        feed.stop()
        rec.close()
    print("loss: frames the feed's queue dropped come from the ring while it has them, the "
          "rest is a GAP with count and sequence numbers; adapter drops a GAP too  OK")


def test_held_when_the_history_has_no_room():
    rec = Rec()
    hub = CanHub(_cfg("hist-held"), log=LOG)
    gated = GatedLine(rec.line, most=64)
    gated.gate.set()
    feed = BusHistory(hub, gated)
    hub.history = feed
    feed.start()
    try:
        hub._handle(_raws(0, 1000))
        assert _wait(lambda: feed.recorded == 1000, 10), feed.describe()
        assert _counters(rec) == list(range(1000))
        assert gated.offers[:4] == [1000, 1000, 256, 64], gated.offers[:10]
        assert all(n <= 64 for n in gated.offers[3:]), gated.offers
        assert feed.lost == 0
    finally:
        feed.stop()
        rec.close()
    print("a crowded memory budget: the frames are held and offered again in smaller parts, "
          "none lost  OK")


def test_history_switched_on_later():
    rec = Rec()
    bus = Bus("hist-late", rec)
    peer = SimNode(bus.name, "peer", RATE)
    try:
        store, rec.line.store = rec.line.store, None   # (history off)
        s, sink = bus.session("late-user")
        peer.send(0x111, b"\x01")
        assert sink.wait(lambda k: len(k.all_frames()) >= 1, 5)
        time.sleep(0.3)
        rec.line.store = store                          # (on again)
        bus.hub.submit(s, [_req(0x112, b"\x02")])
        assert sink.wait(lambda k: len(k.of_kind("tx")) == 1, 5)
        bus.hub.close_session(s, "bye")
        table = rec.reader().session_table()
        row = table[s.history_sid]
        assert row["late"] is True and row["user"] == "late-user" and row["reason"] == "bye"
        assert row["since"] <= row["opened"]
        ids = [e.can_id for e in rec.frames()]
        assert 0x111 not in ids and 0x112 in ids, ids
    finally:
        peer.close()
        bus.close()
    print("a session already open when the history comes on is opened in it late (late, "
          "since)  OK")


# ---------------------------------------------------------------------------- line events
def test_line_events_with_users():
    bus = Bus("hist-events")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        admin, _k = bus.session("root", role="admin")
        result = bus.hub.settings_set(admin, BusSettings(bitrate=RATE, listen_only=False,
                                                        restart_ms=200))
        assert result["ok"], result
        bus.hub.lock_take("alice", ("tx",), 60, "testing", role="operator", peer="10.0.0.2:1")
        bus.hub.lock_release("alice", ("tx",), role="operator")
        bus.hub.lock_take("bob", ("config",), 1, role="operator")
        assert _wait(lambda: bus.hub.lock_holder("config") is None
                     and not bus.hub.locks(), 4)
        bus.hub.record_audit("carol", "can_restbus_start", "rest-bus simulation of ECU1")
        # a replay of a file: replay-start / replay-end by its user, with its session
        path = os.path.join(bus.rec.dir, "in.log")
        w = open_writer("candump", path)
        w.write([Frame(i + 1, 1_700_000_000_000_000_000 + i * 2_000_000, 0, 0x200, 0, 1,
                       bytes([i]), 0) for i in range(5)], "can0")
        w.close()
        job = bus.reg.add(ReplayJob(bus.hub, {}, user="dave", role="operator", path=path))
        assert job.wait(10) and job.state == "done", job.status()
        bus.stop()
        events = bus.rec.line_events()
        whats = [e["what"] for e in events]
        assert whats[0] == "bus-start" and whats[-1] == "bus-stop", whats
        settings = bus.rec.line_events("settings")
        assert settings[0]["user"] == "root" and settings[0]["wanted"]["restart_ms"] == 200, \
            settings
        locks = [(e["action"], e["user"], e["kinds"]) for e in bus.rec.line_events("lock")]
        assert locks == [("take", "alice", ["tx"]), ("release", "alice", ["tx"]),
                         ("take", "bob", ["config"]), ("expired", "", ["config"])], locks
        assert bus.rec.line_events("lock")[0]["note"] == "testing"
        assert bus.rec.line_events("lock")[3]["holders"] == ["bob"]
        rb = bus.rec.line_events("restbus-start")
        assert rb[0]["user"] == "carol" and "ECU1" in rb[0]["detail"], rb
        start, end = bus.rec.line_events("replay-start"), bus.rec.line_events("replay-end")
        assert (start[0]["user"], start[0]["kind"], start[0]["source"], start[0]["file"]) == \
            ("dave", "replay", "file", "in.log"), start
        assert end[0]["state"] == "done" and end[0]["sent"] == 5 and \
            end[0]["job"] == start[0]["job"], end
        job_sid = [e for e in bus.rec.events(types=["line_event"])
                   if e.attrs.get("what") == "replay-start"][0].sid
        table = bus.rec.reader().session_table()
        assert table[job_sid]["kind"] == "job" and table[job_sid]["user"] == "dave", table
        adapter = bus.rec.line_events("adapter")
        assert adapter[0]["state"] == "running", adapter
    finally:
        peer.close()
        bus.rec.close()
    # bus-off on a bit-rate mismatch, and the controller's restarts after it
    bus = Bus("hist-busoff", bus={"restart_ms": 100})
    other = SimNode(bus.name, "other", 250000)
    try:
        s, sink = bus.session()
        bus.hub.submit(s, [_req(0x60), _req(0x61)])
        assert sink.wait(lambda k: len(k.of_kind("tx")) == 2, 5)
        assert _wait(lambda: any(e["state"] == "bus-off"
                                 for e in bus.rec.line_events("bus-state")), 5)
        other.close()
        peer = SimNode(bus.name, "peer", RATE)
        assert _wait(lambda: bus.rec.line_events("bus-restarted"), 5), bus.rec.line_events()
        restarted = bus.rec.line_events("bus-restarted")[0]
        assert restarted["restarts"] >= 1 and restarted["count"] >= 1, restarted
        assert _wait(lambda: bus.rec.line_events("bus-state")[-1]["state"] == "error-active",
                     5), bus.rec.line_events("bus-state")
        peer.close()
    finally:
        bus.close()
    print("line events: bus-start / stop, adapter, settings by the admin, locks taken / "
          "released / expired, restbus-start, replay-start / replay-end; bus-off and the "
          "controller's restarts  OK")


# ---------------------------------------------------------------------------- replay
def _record_traffic(bus, peer, sender, ssink, n_rx=24, n_tx=8):
    """Traffic on the bus: frames of the peer and of `sender`, with gaps. (from, to)."""
    t_from = time.time_ns()
    for i in range(n_rx):
        peer.send(0x200 + i % 5, bytes([i, i ^ 0xFF]))
        if i % 3 == 2:
            bus.hub.submit(sender, [_req(0x300 + i // 3, bytes([0xA0, i]))])
        time.sleep(0.004)
    assert ssink.wait(lambda k: len(k.of_kind("tx")) == n_tx, 5)
    assert _wait(lambda: len([e for e in bus.rec.frames() if e.type == R.CAN_RX]) == n_rx, 5)
    return t_from, time.time_ns()


def _job(bus, spec, user="op", role="operator"):
    return HistoryReplayJob(bus.hub, spec, user=user, role=role,
                            reader=HistoryReader(bus.rec.folder), flush=bus.rec.flush)


def test_replay_from_history_equals_recorded():
    bus = Bus("hist-replay")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        sender, ssink = bus.session("sam")
        t_from, t_to = _record_traffic(bus, peer, sender, ssink)
        recorded = [(e.can_id, e.data) for e in bus.rec.frames(from_ns=t_from, to_ns=t_to)
                    if e.type == R.CAN_RX or e.can_result == "ok"]
        assert len(recorded) == 32, recorded
        span = (bus.rec.frames(from_ns=t_from, to_ns=t_to)[-1].ts
                - bus.rec.frames(from_ns=t_from, to_ns=t_to)[0].ts) / 1e9
        since = len(peer.frames())
        t0 = time.monotonic()
        job = bus.reg.add(_job(bus, {"from": t_from, "to": t_to, "speed": 2}))
        assert job.wait(15) and job.state == "done", job.status()
        took = time.monotonic() - t0
        got = [(r.can_id, r.data) for r in peer.frames()[since:]]
        sent_by_peer = {(0x200 + i % 5, bytes([i, i ^ 0xFF])) for i in range(24)}
        # (the peer does not receive its own frames back from the bus: they come from the hub)
        assert got == recorded, (got, recorded)
        assert sent_by_peer <= set(got)
        result = job.status()["result"]
        assert result["source"] == "history" and result["sent"] == 32 and \
            result["frames"] == 32, result
        assert took >= span / 2 * 0.5, (took, span)
        # one session's own frames, as fast as the bus takes them
        since = len(peer.frames())
        job = bus.reg.add(_job(bus, {"session": sender.history_sid, "asap": True}))
        assert job.wait(15) and job.state == "done", job.status()
        got = [(r.can_id, r.data) for r in peer.frames()[since:]]
        assert got == [(0x300 + i, bytes([0xA0, 3 * i + 2])) for i in range(8)], got
        assert job.status()["result"]["late"] == 0
        # loops never play the replay's own frames again (the range ends at its start)
        since = len(peer.frames())
        job = bus.reg.add(_job(bus, {"from": t_from, "asap": True, "loops": 3}))
        assert job.wait(20) and job.state == "done", job.status()
        assert len(peer.frames()) - since == 3 * job.status()["result"]["frames"], \
            job.status()["result"]
        bus.stop()
        starts = [e for e in bus.rec.line_events("replay-start")
                  if e.get("source") == "history"]
        assert len(starts) == 3 and starts[0]["user"] == "op" and starts[1]["session"] == \
            sender.history_sid, starts
        ends = [e for e in bus.rec.line_events("replay-end") if e["job"] == starts[0]["job"]]
        assert ends and ends[0]["sent"] == 32, ends
        table = bus.rec.reader().session_table()
        jobs = [r for r in table.values() if r["kind"] == "job" and r["user"] == "op"]
        assert len(jobs) == 3 and jobs[0]["frames_out"] == 32, jobs
    finally:
        peer.close()
        bus.rec.close()
    print("replay from the history: a time range equals the recorded frames (in order, speed "
          "2), one session's own frames (asap), loops never replay their own frames; "
          "recorded as replay-start / replay-end  OK")


def test_replay_leaves_out_what_never_was_on_the_bus():
    bus = Bus("hist-replay-skip", tx={"allow_ids": "100-3FF"})
    peer = SimNode(bus.name, "peer", RATE)
    try:
        s, sink = bus.session()
        t_from = time.time_ns()
        bus.hub.submit(s, [_req(0x101, b"\x01"), _req(0x7FF, b"\x02")])   # (0x7FF refused)
        peer.send(0x202, b"\x03")
        assert sink.wait(lambda k: len(k.of_kind("tx")) == 2, 5)
        assert _wait(lambda: len(bus.rec.frames()) >= 3, 5)
        t_to = time.time_ns()
        found = preview(HistoryReader(bus.rec.folder),
                        HistoryReplaySpec.from_dict({"from": t_from, "to": t_to}))
        assert (found["frames"], found["rx"], found["tx"], found["skipped"]) == (2, 1, 1, 1), \
            found
        assert {i["id"] for i in found["ids"]} == {"101", "202"} and found["complete"], found
        rx_only = preview(HistoryReader(bus.rec.folder),
                          HistoryReplaySpec.from_dict({"from": t_from, "to": t_to,
                                                       "direction": "rx"}))
        assert (rx_only["frames"], rx_only["rx"], rx_only["tx"]) == (1, 1, 0), rx_only
        since = len(peer.frames())
        job = bus.reg.add(_job(bus, {"from": t_from, "to": t_to, "asap": True}))
        assert job.wait(10) and job.state == "done", job.status()
        recorded = [(e.can_id, e.data) for e in bus.rec.frames(from_ns=t_from, to_ns=t_to)
                    if e.type == R.CAN_RX or e.can_result == "ok"]
        assert sorted(recorded) == [(0x101, b"\x01"), (0x202, b"\x03")], recorded
        assert [(r.can_id, r.data) for r in peer.frames()[since:]] == recorded, \
            peer.frames()[since:]
        assert job.status()["result"]["skipped"] == 1, job.status()["result"]
    finally:
        peer.close()
        bus.close()
    print("replay: a frame that was refused (never on the bus) is not sent; the preview counts "
          "what would go  OK")


def test_replay_refusals_as_a_file_replay():
    bus = Bus("hist-replay-policy")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        sender, ssink = bus.session("sam")
        t_from, t_to = _record_traffic(bus, peer, sender, ssink, n_rx=6, n_tx=2)
        spec = {"from": t_from, "to": t_to}
        for bad, code in (({}, "bad-request"),
                          ({"from": t_to, "to": t_from}, "bad-request"),
                          ({"from": t_from, "asap": True, "gap_ms": 5}, "bad-request"),
                          ({"from": t_from, "format": "asc"}, "bad-request"),
                          ({"from": "yesterday"}, "bad-request"),
                          ({"session": -1}, "bad-request")):
            try:
                HistoryReplaySpec.from_dict(bad)
                raise AssertionError(f"{bad} was taken")
            except JobError as e:
                assert e.code == code, (bad, e.code)
        for spec_bad, code in (({"session": 999}, "not-found"),
                               ({"from": 1, "to": 2}, "bad-request")):
            try:
                bus.reg.add(_job(bus, spec_bad))
                raise AssertionError(f"{spec_bad} started")
            except JobError as e:
                assert e.code == code, (spec_bad, e.code, e.detail)
        try:
            bus.reg.add(_job(bus, spec, user="vic", role="viewer"))
            raise AssertionError("a viewer replayed")
        except JobError as e:
            assert e.code == "not-allowed", e.code
        bus.hub.lock_take("other", ("tx",), 60, role="operator")
        try:
            bus.reg.add(_job(bus, spec))
            raise AssertionError("replayed under somebody else's lock")
        except JobError as e:
            assert e.code == "locked", e.code
        bus.hub.lock_release("other")
        # the lock taken while it runs ends it
        job = bus.reg.add(_job(bus, {**spec, "speed": 0.02}))
        time.sleep(0.3)
        bus.hub.lock_take("other", ("tx",), 60, role="operator")
        assert job.wait(10) and job.state == "error" and job.error["code"] == "locked", \
            job.status()
        bus.hub.lock_release("other")
        # transmission off, listen only
        cfg = _cfg(bus.name, tx={"enabled": False})
        cfg.id = bus.hub.bus.id
        assert bus.hub.update(cfg)
        try:
            bus.reg.add(_job(bus, spec))
            raise AssertionError("replayed with transmission off")
        except JobError as e:
            assert e.code == "tx-disabled", e.code
    finally:
        peer.close()
        bus.close()
    bus = Bus("hist-replay-listen", bus={"listen_only": True})
    try:
        bus.rec.line.event("marker")
        bus.rec.store.can_rx([Frame(1, time.time_ns(), 0, 0x100, 0, 1, b"\x01", 0)])
        try:
            bus.reg.add(_job(bus, {"from": 1}))
            raise AssertionError("replayed on a listen-only bus")
        except JobError as e:
            assert e.code == "listen-only", e.code
    finally:
        bus.close()
    assert parse_time("2026-12-13T10:00:00Z", "from") == 1797156000 * 10**9
    assert parse_time("2026-12-13T13:00:00+03:00", "from") == 1797156000 * 10**9
    assert parse_time("1797156000000000000", "to") == 1797156000 * 10**9
    print("replay refusals as a file's: bad settings, no such session, an empty range, a "
          "viewer, somebody else's lock (also taken while it runs), transmission off, "
          "listen-only  OK")


# ---------------------------------------------------------------------------- vcan
def vcan_replay_equals_recorded():
    from ser2netweb.can import socketcan as sc
    rec = Rec()
    cfg = CanBusConfig.from_dict({"name": "vcan0", "adapter": {"backend": "socketcan",
                                                               "channel": "vcan0"},
                                  "bus": {"fd": True, "listen_only": False},
                                  "tx": {"enabled": True}})
    hub = CanHub(cfg, log=LOG)
    attach(hub, rec.line, LOG)
    hub.start()
    out = socket.socket(sc.AF_CAN, socket.SOCK_RAW, sc.CAN_RAW)
    out.setsockopt(sc.SOL_CAN_RAW, sc.CAN_RAW_FD_FRAMES, 1)
    out.bind(("vcan0",))
    try:
        assert _wait(lambda: hub.state == "running", 5), hub.snapshot()
        frames = [(0x100 + i % 7, 0, bytes([i, 1, 2, 3])) for i in range(40)]
        frames += [(0x18DAF110 | CAN_EFF_FLAG, 0x01 | 0x02, bytes(range(16))),
                   (0x7E0, 0, b"")]
        t_from = time.time_ns()
        for can_id, flags, data in frames:
            out.send(sc.pack_frame(can_id, flags, len(data), data))
            time.sleep(0.001)
        assert _wait(lambda: len(rec.frames()) >= len(frames), 5), len(rec.frames())
        t_to = time.time_ns()
        recorded = [(e.can_id, e.can_flags & 0x03, e.data) for e in rec.frames(from_ns=t_from,
                                                                              to_ns=t_to)]
        assert recorded == [(c, f, d) for c, f, d in frames], recorded[:5]
        listen = socket.socket(sc.AF_CAN, socket.SOCK_RAW, sc.CAN_RAW)
        listen.setsockopt(sc.SOL_CAN_RAW, sc.CAN_RAW_FD_FRAMES, 1)
        listen.bind(("vcan0",))
        listen.settimeout(5)
        reg = JobRegistry()
        job = reg.add(HistoryReplayJob(hub, {"from": t_from, "to": t_to, "asap": True},
                                       user="op", role="operator",
                                       reader=HistoryReader(rec.folder), flush=rec.flush))
        got = []
        while len(got) < len(frames):
            can_id, flags, _length, data = sc.unpack_frame(listen.recv(72))
            got.append((can_id, flags & 0x03, data))
        assert job.wait(10) and job.state == "done", job.status()
        listen.close()
        want = [(c, f, d) for c, f, d in frames]
        assert got == want, [(i, g, w) for i, (g, w) in enumerate(zip(got, want)) if g != w]
    finally:
        out.close()
        hub.stop()
        rec.close()
    print("vcan: frames another program sent are recorded (CAN FD too); a replay of their "
          "range puts the same frames on vcan0 again  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_sessions_of_every_kind()
    test_rx_and_tx_records_with_results()
    test_gap_when_the_queue_overflows()
    test_held_when_the_history_has_no_room()
    test_history_switched_on_later()
    test_line_events_with_users()
    test_replay_from_history_equals_recorded()
    test_replay_leaves_out_what_never_was_on_the_bus()
    test_replay_refusals_as_a_file_replay()
    have = sys.platform.startswith("linux") and os.path.exists("/sys/class/net/vcan0")
    if not have:
        why = "not Linux" if not sys.platform.startswith("linux") else \
            "no vcan0 (tools/in_netns.sh creates it)"
        if OPT_IN:
            print(f"FAIL the CAN history's vcan part was requested (SER2NETWEB_VCAN_TESTS=1) "
                  f"but {why}")
            return 1
        print(f"SKIP the CAN history's vcan part: {why}; set SER2NETWEB_VCAN_TESTS=1 to fail "
              "instead")
    else:
        vcan_replay_equals_recorded()
    print("\nPASS: the CAN traffic history")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
