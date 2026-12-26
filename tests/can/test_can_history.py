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
compression) is tests/can/test_can_history_load.py.

Pure Python on the simulated bus; the vcan part prints a SKIP line without vcan0 (set
SER2NETWEB_VCAN_TESTS=1 to fail instead). Run: python3 tests/can/test_can_history.py
"""
import datetime as dt
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import envvars
from ser2netweb.can import history_replay as history_replay_module
from ser2netweb.can.backend import BusSettings, RawRx
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import open_writer
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_TX, Frame,
                                  TxRequest)
from ser2netweb.can.history import BusHistory, attach, tx_result
from ser2netweb.can.history_replay import (HistoryReplayJob, HistoryReplaySpec, history_frames,
                                           parse_time, preview)
from ser2netweb.can.hub import CanHub, CollectSink
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.record import RecordManager
from ser2netweb.can.replay import ReplayJob
from ser2netweb.can.scheduler import TxOutcome
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.history import records as R
from ser2netweb.history.records import Event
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


def _plain(attrs):
    """A control record's attrs without the engine's own (steady stamp, a given time it
    bounded): what the CAN lane wrote."""
    return {k: v for k, v in attrs.items() if k not in ("mono_ns", "ts_given", "mono_given")}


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
        self.store.flush().result(60)

    def reader(self):
        self.flush()
        return HistoryReader(self.folder)

    def events(self, **kw):
        return list(self.reader().iter_events(**kw))

    def line_events(self, what=None):
        return [_plain(e.attrs) for e in self.events(types=["line_event"])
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
        # (the retries take the adapter to error passive: in its history before the flush
        # ends them; under load that takes a moment, sampled twice a second)
        assert _wait(lambda: bus.hub.link().state == "error-passive", 10), bus.hub.link()
        assert _wait(lambda: "error-passive" in [e["state"] for e in
                                                 bus.rec.line_events("bus-state")], 10)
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
    """A Line whose first offer_can waits until `gate` is set (a writer far behind), which
    refuses offers bigger than `most` items (a crowded memory budget), and refuses the first
    `refuse_tx` offers that hold transmit results."""

    def __init__(self, line, most=1 << 30, refuse_tx=0):
        self.inner = line
        self.gate = threading.Event()
        self.waiting = threading.Event()
        self.most = most
        self.refuse_tx = refuse_tx
        self.offers: list[int] = []
        self.tx_offers = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def offer_can(self, items, mono_ns=None, *, offset_ns=None):
        items = list(items)
        if any(len(x) == 3 for x in items):   # (a transmit result: (sid, frame, result))
            self.tx_offers += 1
            if self.tx_offers <= self.refuse_tx:
                return False
        else:
            self.offers.append(len(items))
        if not self.gate.is_set():
            self.waiting.set()
            self.gate.wait(10)
        if len(items) > self.most:
            return False
        return self.inner.offer_can(items, mono_ns, offset_ns=offset_ns)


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
        # (the 10 frames held for the line count against the 100 too: 90 more queued)
        assert feed._dropped == 300, feed._dropped
        assert feed.describe()["queued"] == 100, feed.describe()
        gated.gate.set()
        assert feed.sync(10)   # (the tail the queue dropped is in after a sync)
        assert feed.recorded == 400, feed.describe()
        hub._handle(_raws(400, 5))
        assert _wait(lambda: feed.recorded == 405, 5), feed.describe()
        assert _counters(rec) == list(range(405))
        assert feed.lost == 0 and feed.recovered == 300, feed.describe()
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
        gaps = [_plain(e.attrs) for e in rec.events(types=["gap"])]
        assert gaps == [{"why": "hub-queue-full", "frames": 250, "first_seq": 101,
                         "last_seq": 350}], gaps
        got = _counters(rec)
        assert got == list(range(100)) + list(range(350, 400)), (len(got), got[90:110])
        assert feed.recorded == 150 and feed.lost == 250 and feed.recovered == 50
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
        gaps = [_plain(e.attrs) for e in rec.events(types=["gap"])]
        assert gaps[-1] == {"why": "adapter-dropped", "frames": 7}, gaps
        middle = gaps[1]
        assert middle["why"] == "hub-queue-full" and middle["first_seq"] == 501, gaps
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
        assert gated.offers[:3] == [512, 128, 64], gated.offers[:10]
        assert all(n <= 64 for n in gated.offers[2:]), gated.offers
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
        assert adapter[0]["state"] == "running" and adapter[0]["confirms_tx"] is True, adapter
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
        jobs = sorted((r for r in table.values() if r["kind"] == "job" and r["user"] == "op"),
                      key=lambda r: r["sid"])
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
        assert _wait(lambda: time.time_ns() > t_to, 5)   # (not in the replay's own tick)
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


# ---------------------------------------------------------------------------- review fixes
class _SlowStore:
    """A store whose flush() waits first (a history writer that is behind)."""

    def __init__(self, store, delay):
        self.store, self.delay = store, delay

    def flush(self):
        time.sleep(self.delay)
        return self.store.flush()


class _FakeHistory:
    def __init__(self, rec, delay=0.0):
        self.rec, self.delay = rec, delay

    def store(self, key):
        return _SlowStore(self.rec.store, self.delay)

    def reader(self, key):
        return HistoryReader(self.rec.folder)


class _FakeCan:
    """What RecordManager needs of a CanManager, for one Bus."""

    def __init__(self, bus, history):
        self._bus = bus
        bid = bus.hub.bus.id
        self.state = SimpleNamespace(config=SimpleNamespace(
            get_can_bus=lambda b: bus.hub.bus if b == bid else None), history=history)
        self.jobs = bus.reg
        self.loggers = {}

    def hub(self, bus_id):
        return self._bus.hub

    def job_audit(self, bus_id):
        return None


def test_replay_start_leaves_the_job_registry_free():
    bus = Bus("hist-h1")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        sender, ssink = bus.session("sam")
        t_from, t_to = _record_traffic(bus, peer, sender, ssink, n_rx=6, n_tx=2)
        records = RecordManager(_FakeCan(bus, _FakeHistory(bus.rec, delay=1.5)))
        out = {}

        def start():
            out["job"] = records.history_replay(bus.hub.bus.id, {"from": t_from, "to": t_to},
                                                user="op", role="operator")
        th = threading.Thread(target=start)
        th.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        bus.reg.jobs(bus.hub.bus.id)          # (what CanManager.status() calls on the loop)
        waited = time.monotonic() - t0
        th.join(15)
        assert waited < 0.2, f"the job registry was held {waited:.2f} s"
        job = out["job"]
        assert job.wait(15) and job.state == "done", job.status()
        # a job given to the registry itself (its check of the source in its start): the
        # registry's lock is not held while it starts either
        slow = _SlowStore(bus.rec.store, 1.5)
        job = HistoryReplayJob(bus.hub, {"from": t_from, "to": t_to}, user="op",
                               role="operator", reader=HistoryReader(bus.rec.folder),
                               flush=lambda: slow.flush().result(60))
        th = threading.Thread(target=bus.reg.add, args=(job,))
        th.start()
        time.sleep(0.3)
        t0 = time.monotonic()
        listed = bus.reg.jobs(bus.hub.bus.id)
        waited = time.monotonic() - t0
        th.join(15)
        assert waited < 0.2 and job in listed, (waited, listed)
        assert job.wait(15) and job.state == "done", job.status()
        # nothing to send: refused before it is registered (the scan is complete)
        try:
            RecordManager(_FakeCan(bus, _FakeHistory(bus.rec))).history_replay(
                bus.hub.bus.id, {"from": t_from, "to": t_to, "direction": "rx",
                                 "ids": "7FF"}, user="op", role="operator")
            raise AssertionError("a replay with nothing to send started")
        except JobError as e:
            assert e.code == "bad-request", e.code
    finally:
        peer.close()
        bus.close()
    print("a history replay's start writes and reads the history before the job registry's "
          "lock: the bus pages are not held up  OK")


def test_frames_of_a_session_that_closes():
    bus = Bus("hist-h2", tx={"window": 1})
    peer = SimNode(bus.name, "peer", RATE)
    try:
        s, sink = bus.session("alice")
        peer.set_online(False)                     # nobody acknowledges: retried forever
        codes = bus.hub.submit(s, [_req(0x100 + i, bytes([i]), max_age_ns=10_000_000_000)
                                   for i in range(5)])
        assert codes == ["queued"] * 5, codes
        time.sleep(0.3)
        hsid = s.history_sid
        bus.hub.close_session(s, "client went away")
        peer.set_online(True)
        assert _wait(lambda: any(r.can_id == 0x100 for r in peer.frames()), 5)
        assert _wait(lambda: hsid in bus.rec.reader().session_table() and not
                     bus.rec.reader().session_table()[hsid]["open"], 10)
        tx = [e for e in bus.rec.frames() if e.type == R.CAN_TX]
        assert [(e.can_id, e.sid, e.can_result) for e in tx] == \
            [(0x101, hsid, "failed"), (0x102, hsid, "failed"), (0x103, hsid, "failed"),
             (0x104, hsid, "failed"), (0x100, hsid, "ok")], tx
        row = bus.rec.reader().session_table()[hsid]
        assert row["close_no"] > max(e.no for e in tx), "the close after its frames"
        assert (row["reason"], row["frames_out"], row["failed"]) == \
            ("client went away", 1, 4), row
    finally:
        peer.close()
        bus.close()
    print("a session that closes: its queued frames are CAN_TX failed of it, the one in "
          "flight its CAN_TX ok when it went, and its close after them  OK")


def test_refusals_are_bounded():
    rec = Rec()
    name = "hist-m1"
    SimBus.discard(name)
    hub = CanHub(_cfg(name), log=LOG)
    gated = GatedLine(rec.line)
    feed = BusHistory(hub, gated, queue_frames=1000)
    hub.history = feed
    hub.start()
    peer = SimNode(name, "peer", RATE)
    try:
        assert _wait(lambda: hub.state == "running", 5)
        peer.send(0x100, b"\x01")                    # held at the gate: the feed waits
        assert gated.waiting.wait(5)
        v = hub.open_session("socketcand", "10.0.0.66:5555", "viewer", "10.0.0.66:5555",
                             False, CollectSink())
        n = 0
        longest = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.5:
            hub.submit(v, [_req(0x123, bytes([n & 0xFF] * 8)) for _ in range(100)])
            n += 100
            longest = max(longest, len(feed._q))
        assert longest < 200, f"the feed's queue grew to {longest} with {n} refusals"
        gated.gate.set()
        assert feed.sync(30)
        hub.close_session(v, "bye")
        assert feed.sync(30)
        rec.flush()
        refused = [e for e in rec.frames() if e.type == R.CAN_TX and e.can_result == "refused"]
        summaries = rec.line_events("tx-refused")
        counted = sum(e["count"] for e in summaries)
        assert len(refused) <= 3 * 20 and summaries, (len(refused), summaries)
        assert len(refused) + counted == n, (len(refused), counted, n)
        assert all(e["refusals"] == {"not-allowed": e["count"]} for e in summaries), summaries
        row = rec.reader().session_table()[v.history_sid]
        assert row["refusals"] == {"not-allowed": n} and row["refused"] == n, row
    finally:
        peer.close()
        hub.stop()
        rec.close()
    print("refusals: one by one up to 20 per second and session, the rest counted in "
          "tx-refused events; the queue stays small while the history is behind  OK")


def test_event_times_are_when_they_happened():
    rec = Rec()
    name = "hist-m2"
    SimBus.discard(name)
    hub = CanHub(_cfg(name), log=LOG)
    gated = GatedLine(rec.line)
    feed = BusHistory(hub, gated)
    hub.history = feed
    hub.start()
    peer = SimNode(name, "peer", RATE)
    try:
        assert _wait(lambda: hub.state == "running", 5)
        peer.send(0x100, b"\x01")
        assert gated.waiting.wait(5)
        opened = time.time_ns()
        s = hub.open_session("web", "ali", "operator", "10.0.0.5:1", True, CollectSink())
        hub.lock_take("ali", ("tx",), 60, role="operator")
        time.sleep(1.0)
        gated.gate.set()
        assert feed.sync(10)
        rec.flush()
        evs = [e for e in rec.events(types=["session_open", "line_event"])
               if e.type == R.SESSION_OPEN or e.attrs.get("what") == "lock"]
        assert len(evs) == 2, evs
        assert all(0 <= e.ts - opened < 300_000_000 for e in evs), \
            [(e.name, (e.ts - opened) / 1e9) for e in evs]
        hub.close_session(s)
    finally:
        peer.close()
        hub.stop()
        rec.close()
    print("a session's open and a lock are recorded with the time they happened, also when "
          "the history hands them over a second later  OK")


def test_replay_streams_and_stops_at_once():
    bus = Bus("hist-m3")
    try:
        base = time.time_ns() - 300 * 10**9
        n = 100_000
        chunk = []
        for i in range(n):
            chunk.append(Frame(i + 1, base + i * 1_000_000, 0, 0x100 + (i & 0xFF), 0, 8,
                               i.to_bytes(8, "little"), 0))
            if len(chunk) == 4000:
                while not bus.rec.store.offer_can_rx(chunk):
                    time.sleep(0.01)
                chunk = []
        bus.rec.flush()
        t0 = time.monotonic()
        job = bus.reg.add(_job(bus, {"from": base, "to": base + n * 1_000_000}))
        assert _wait(lambda: job.status()["result"].get("submitted", 0) >= 1, 2), \
            job.status()
        first = time.monotonic() - t0
        result = job.status()["result"]
        assert result["estimated"] and result["frames"] >= n, result
        t1 = time.monotonic()
        job.stop("op")
        assert job.wait(5) and job.state == "cancelled", job.status()
        took = time.monotonic() - t1
        assert first < 1.5 and took < 1.0, (first, took)
    finally:
        bus.close()
    print("a history replay sends its first frame without reading the range first (an "
          "estimate from the block index) and ends at once when stopped  OK")


def test_asap_keeps_the_gap_between_loops():
    bus = Bus("hist-m4")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        t_from = time.time_ns()
        for i in range(30):
            peer.send(0x200 + i % 7, bytes(8))
        assert _wait(lambda: len([e for e in bus.rec.frames(from_ns=t_from)
                                  if e.type == R.CAN_RX]) >= 30, 10)
        t_to = time.time_ns()
        since = len(peer.received)
        job = bus.reg.add(_job(bus, {"from": t_from, "to": t_to, "asap": True, "loops": 2,
                                     "loop_gap_ms": 400}))
        assert job.wait(20) and job.state == "done", job.status()
        ts = [r.ts for r in peer.received[since:] if not r.own]
        assert len(ts) == 60, len(ts)
        pause = max((ts[i + 1] - ts[i]) / 1e9 for i in range(len(ts) - 1))
        assert pause >= 0.35, f"the largest pause between frames was {pause:.3f} s"
        result = job.status()["result"]
        assert result["lag_max_ms"] < 300, result   # (from hand-over: no loop gap in it)
    finally:
        peer.close()
        bus.close()
    print("as fast as possible: the gap between loops is kept, the lag is from hand-over  OK")


def test_periodic_beats_that_fail_are_recorded():
    bus = Bus("hist-l3")
    peer = SimNode(bus.name, "peer", RATE)
    try:
        s, sink = bus.session("pat")
        admin, _k = bus.session("root", role="admin")
        peer.set_online(False)
        job_id = bus.hub.periodic_add(s, TxRequest(0, 0x321, 0, 1, b"\x07", 0, 0), 20_000_000)
        time.sleep(0.4)
        bus.hub.flush(admin)
        bus.hub.periodic_remove(s, job_id)
        peer.set_online(True)
        tx = [e for e in bus.rec.frames() if e.type == R.CAN_TX and e.can_id == 0x321]
        assert tx and all(e.sid == s.history_sid and e.can_result == "failed" for e in tx), tx
        assert not [d for d in sink.of_kind("tx")], "a beat's end is the history's only"
    finally:
        peer.close()
        bus.close()
    print("periodic beats that fail (here: flushed) are CAN_TX failed of their session  OK")


def test_transmit_results_held_like_frames():
    rec = Rec()
    hub = CanHub(_cfg("hist-l7"), log=LOG)
    gated = GatedLine(rec.line, refuse_tx=5)
    gated.gate.set()
    feed = BusHistory(hub, gated)
    hub.history = feed
    feed.start()
    try:
        s = hub.open_session("api", "tess", "operator", "", True, None)
        hub.tx_outcomes([TxOutcome(s.id, 1, "expired", can_id=0x222, flags=0, data=b"\x01")])
        assert feed.sync(5)
        tx = [e for e in rec.frames() if e.type == R.CAN_TX]
        assert [(e.sid, e.can_id, e.can_result) for e in tx] == \
            [(s.history_sid, 0x222, "expired")], tx
        assert gated.tx_offers >= 6 and not rec.events(types=["gap"])
    finally:
        feed.stop()
        rec.close()
    print("a transmit result the history has no room for is held and offered again, as "
          "frames are  OK")


def test_remote_requests_keep_their_length():
    bus = Bus("hist-m7", tx={"allow_ids": "100-1FF"})
    peer = SimNode(bus.name, "peer", RATE)
    other = SimNode(bus.name, "other", RATE)
    try:
        s, sink = bus.session("rita")
        t_from = time.time_ns()
        peer.send(0x123 | CAN_RTR_FLAG, b"", length=8)
        # (recorded before the refused one: a replay leaves out a frame that is earlier than the
        # first record it reads, and under load the refused one was written first now and then)
        assert _wait(lambda: any(e.type == R.CAN_RX for e in bus.rec.frames(from_ns=t_from)), 5)
        bus.hub.submit(s, [TxRequest(1, 0x7E0 | CAN_RTR_FLAG, 0, 3, b"", 0, 0)])  # (refused)
        assert sink.wait(lambda k: len(k.of_kind("tx")) == 1, 5)
        assert _wait(lambda: any(e.type == R.CAN_TX for e in bus.rec.frames(from_ns=t_from)), 5)
        t_to = time.time_ns()
        events = bus.rec.frames(from_ns=t_from)
        rx = [e for e in events if e.type == R.CAN_RX][0]
        assert (rx.can_id, rx.data, rx.can_len) == (0x123 | CAN_RTR_FLAG, b"", 8), rx
        refused = [e for e in events if e.type == R.CAN_TX][0]
        assert (refused.can_result, refused.can_len) == ("refused", 3), refused
        since = len(other.received)
        job = bus.reg.add(_job(bus, {"from": t_from, "to": t_to}))
        assert job.wait(10) and job.state == "done", job.status()
        got = [r for r in other.received[since:] if r.can_id & CAN_RTR_FLAG]
        assert [(r.can_id, r.length) for r in got] == [(0x123 | CAN_RTR_FLAG, 8)], got
    finally:
        peer.close()
        other.close()
        bus.close()
    print("a remote request keeps the DLC it asks for (received, refused) and a replay sends "
          "it with that DLC  OK")


# ---------------------------------------------------------------------------- re-review fixes
class _TakeAll:
    """A line that takes everything at once (counts what it got)."""
    recording = True
    store = None

    def __init__(self):
        self.rx = self.tx = self.calls = 0

    def offer_can(self, items, mono_ns=None, *, offset_ns=None):
        self.calls += 1
        tx = sum(1 for x in items if len(x) == 3)
        self.tx += tx
        self.rx += len(items) - tx
        return True


class _NoHub:
    _seq = 0


def test_transmit_results_handed_over_in_runs():
    for every, n in ((1, 20_000), (3, 30_000)):
        line = _TakeAll()
        feed = BusHistory(_NoHub(), line)
        pending = feed._pending
        for i in range(n):
            f = Frame(i + 1, i, 0, 0x100, 0, 1, b"\x01", 0)
            pending.append(("tx", 1, f, "ok", 1) if i % every == 0 else f)
        t0 = time.perf_counter()
        feed._offer()
        took = time.perf_counter() - t0
        tx = n // every + (1 if n % every else 0)
        assert (line.tx, line.rx, len(pending)) == (tx, n - tx, 0), (line.tx, line.rx)
        # (frames and results together: one call per OFFER_FRAMES items, mixed or not)
        assert line.calls == -(-n // 512), line.calls
        print(f"  {tx} transmit results among {n} items: {line.calls} hand-overs "
              f"({n / took:.0f} items/s here, for information)")
    print("frames and transmit results go to the line together: one hand-over per 512 "
          "items, whatever the timer's resolution  OK")

class _BigSink:
    def __init__(self):
        self.buffer = bytearray(1 << 16)

    def frames(self, batch):
        pass

    def event(self, kind, data):
        pass


def test_closed_sessions_keep_no_buffers():
    import gc
    import weakref
    bus = Bus("hist-n2")
    try:
        refs = []
        for i in range(50):
            sink = _BigSink()
            refs.append(weakref.ref(sink))
            s = bus.hub.open_session("web", f"u{i}", "viewer", f"10.0.0.{i + 1}:1", False, sink)
            bus.hub.close_session(s, "gone")
            del sink, s
        assert bus.hub.history.sync(10)
        gc.collect()
        alive = sum(1 for r in refs if r() is not None)
        assert alive == 0, f"{alive} closed sessions' sinks kept"
        assert len(bus.hub.history._closed_sessions) == 50
    finally:
        bus.close()
    print("a closed session leaves only its identity in the feed, never its buffers  OK")


def test_refusal_after_the_close_is_not_its_frame():
    bus = Bus("hist-n6", tx={"window": 1})
    peer = SimNode(bus.name, "peer", RATE)
    try:
        s, sink = bus.session("alice")
        peer.set_online(False)
        assert bus.hub.submit(s, [_req(0x100, b"\x01", max_age_ns=10_000_000_000)]) == \
            ["queued"]
        time.sleep(0.3)
        hsid = s.history_sid
        bus.hub.close_session(s, "client went away")
        assert bus.hub.submit(s, [_req(0x101, b"\x02")]) == ["not-allowed"]   # (too late)
        time.sleep(0.2)
        peer.set_online(True)
        assert _wait(lambda: hsid in bus.rec.reader().session_table() and not
                     bus.rec.reader().session_table()[hsid]["open"], 10)
        evs = [e for e in bus.rec.events() if e.sid == hsid]
        assert [(e.name, e.can_id, e.can_result) for e in evs if e.type != R.SESSION_OPEN] \
            == [("can_tx", 0x100, "ok"), ("session_close", None, "")], evs
        row = bus.rec.reader().session_table()[hsid]
        assert (row["frames_out"], row["failed"]) == (1, 0), row
        assert s.id not in bus.hub.history._refusals
    finally:
        peer.close()
        bus.close()
    print("a frame refused after its session closed is neither recorded nor taken for the "
          "frame the close waits for  OK")


class _StampLine:
    """A line that takes frames and results with offset_ns and records what it got."""
    recording = True
    store = None

    def __init__(self):
        self.got = []

    def offer_can(self, items, mono_ns=None, *, offset_ns=None):
        self.got.append(("can", list(items), offset_ns))
        return True

    def event(self, what, user="", sid=0, *, ts=None, **details):
        self.got.append(("event", what, ts, details.get("mono_ns")))

    def open_session(self, *a, ts=None, **attrs):
        return 0

    def close_session(self, *a, **kw):
        pass

    def lost(self, *a, **kw):
        pass


def test_feed_hands_over_steady_stamps():
    year = 365 * 86400 * 10**9
    hour = 3600 * 10**9
    clock = {"steady": 10**12, "off": 1_700_000_000 * 10**9}
    line = _StampLine()
    feed = BusHistory(_NoHub(), line, wall_ns=lambda: clock["steady"] + clock["off"],
                      steady_ns=lambda: clock["steady"])
    seq = [0]
    taken = []   # (frame, the steady time it was taken at)

    def batch(n):
        out = []
        for _ in range(n):
            seq[0] += 1
            clock["steady"] += 1_000_000
            f = Frame(seq[0], clock["steady"] + clock["off"], 0, 0x100, 0, 1, b"\x01", 0)
            out.append(f)
            taken.append((f, clock["steady"]))
        feed.frames(out)

    batch(3)
    clock["off"] += 3 * year          # the first clock sync of a computer without a clock
    batch(3)
    clock["off"] -= hour              # a step back ...
    batch(2)
    clock["off"] += hour              # ... and one forward again
    batch(2)
    clock["off"] += 30_000_000        # (a slew: no new hand-over for 30 ms)
    batch(2)
    clock["steady"] += 1_000_000
    feed.outcomes([TxOutcome(5, 0, "expired", "", 0, clock["steady"] + clock["off"], 0,
                             0x200, 0, b"\x02", False, 1)])
    taken_tx = clock["steady"]
    feed.event("flush", user="op")
    event_at = (clock["steady"] + clock["off"], clock["steady"])
    feed._drain()                     # (everything handed over after the last step)
    runs = [g for g in line.got if g[0] == "can"]
    # (the last run: 2 + 2 frames across the 30 ms slew, and the result after them)
    assert [len(g[1]) for g in runs] == [3, 3, 2, 5], [len(g[1]) for g in runs]
    steady_of = {f.seq: t for f, t in taken}
    for _k, items, offset in runs[:3]:
        assert [f.ts - offset for f in items] == [steady_of[f.seq] for f in items]
    *frames, result = runs[3][1]
    offset = runs[3][2]
    for f in frames:   # (exact, but for the 30 ms slew inside the run)
        assert 0 <= f.ts - offset - steady_of[f.seq] <= 30_000_000, (f, offset)
    sid, f, what = result
    assert what == "expired" and 0 <= f.ts - offset - taken_tx <= 30_000_000, result
    ev = [g for g in line.got if g[0] == "event"]
    assert ev == [("event", "flush", event_at[0], event_at[1])], ev
    print("the feed hands frames and results over with wall - steady of when the hub got "
          "them (a run never spans a step: two opposite steps, a jump of years), sessions "
          "and events with their steady time  OK")


class _Stamped(Event):
    """A CAN event with the steady stamp the history engine gives it (Event.mono_ns)."""
    __slots__ = ("_mono",)

    def __init__(self, no, ts, rtype, payload, mono):
        super().__init__(no, ts, rtype, 0, payload)
        self._mono = mono

    @property
    def mono_ns(self):
        return self._mono


def test_replay_timed_by_steady_stamps():
    year = 365 * 86400 * 10**9
    hour = 3600 * 10**9
    wall0, steady0 = 1_700_000_000 * 10**9, 5 * 10**12
    # offsets (wall - steady) as the clock was: set, +3 years, -1 h, +1 h; a late frame
    offs = [0, 0, 3 * year, 3 * year, 3 * year - hour, 3 * year, 3 * year, 3 * year]
    evs = []
    for i, off in enumerate(offs):
        mono = steady0 + i * 10_000_000
        evs.append(_Stamped(i + 1, wall0 + off + i * 10_000_000, R.CAN_RX,
                            R.can_payload(0x100 + i, 0, bytes([i])), mono))
    late = evs[6]   # (received before the last step, handed over after it: its own stamp)
    evs[6] = _Stamped(7, wall0 + 3 * year - hour + 6 * 10_000_000, R.CAN_RX,
                      late.payload, late.mono_ns)
    # records without a stamp (written before the history kept them) go on from the last
    evs.append(Event(9, wall0 + 3 * year + 80_000_000 + 999 * hour, R.CAN_RX, 0,
                     R.can_payload(0x1FF, 0, b"\x09")))
    evs.append(Event(10, wall0 + 3 * year + 90_000_000 + 999 * hour, R.CAN_RX, 0,
                     R.can_payload(0x1FF, 0, b"\x0a")))
    got = list(history_frames(_Events(evs), HistoryReplaySpec.from_dict({"from": 1}),
                              until_no=99, to_ns=None))
    times = [f.ts - got[0][1].ts for _k, f in got]
    assert times == [i * 10_000_000 for i in range(8)] + [70_000_000, 80_000_000], times
    print("replay: timed by the steady stamps the history keeps (two opposite steps, a jump "
          "of years, a late frame); records without one go on from the last  OK")

def test_loop_cache_is_bounded():
    from ser2netweb.can.history_replay import LOOP_CACHE_BYTES, _LoopCache
    cache = _LoopCache()
    n = 0
    while cache.add(n * 1000, TxRequest(0, 0x100 + (n & 0x3FF), 0, 8,
                                        n.to_bytes(8, "little"), 0, 0)):
        n += 1
    assert cache.size() <= LOOP_CACHE_BYTES and n > 200_000, (cache.size(), n)
    got = list(cache.items(7))
    assert len(got) == n and got[5] == (5000, TxRequest(0, 0x105, 0, 8,
                                                         (5).to_bytes(8, "little"), 0, 7))
    print(f"replay loop cache: {n} classic frames in at most {LOOP_CACHE_BYTES >> 20} MiB "
          f"({cache.size() / n:.0f} B/frame)  OK")


def test_job_limit_before_the_history_is_read():
    bus = Bus("hist-n10")
    try:
        bus.reg.per_bus = 1
        blocker = ReplayJob.__new__(ReplayJob)   # (a running job taking the bus's place)
        blocker.hub, blocker.id, blocker.state, blocker.configures = bus.hub, "x1", \
            "running", False
        blocker.ended = 0.0
        bus.reg._jobs["x1"] = blocker
        read = []

        class Reader:
            def usage(self):
                read.append(1)
                return {"segments": 1, "records": 1}

        records = RecordManager(_FakeCan(bus, _FakeHistory(bus.rec)))
        records._history_source = lambda bid: (Reader(), None, "c-x")
        try:
            records.history_replay(bus.hub.bus.id, {"from": 1}, user="op", role="operator")
            raise AssertionError("started beyond the limit")
        except JobError as e:
            assert e.code == "busy", e.code
        assert not read, "the history was read before the limit was looked at"
        del bus.reg._jobs["x1"]
    finally:
        bus.close()
    print("a history replay beyond the bus's job limit is refused before the history is "
          "read  OK")


def test_link_reading_without_change_keeps_gathering():
    from ser2netweb.can.backend import LinkInfo
    rec = Rec()
    hub = CanHub(_cfg("hist-n11"), log=LOG)
    feed = BusHistory(hub, rec.line)
    try:
        feed.link(LinkInfo(state="error-active", up=True))
        assert feed._urgent.is_set()
        feed._urgent.clear()
        feed.link(LinkInfo(state="error-active", up=True))   # (nothing new)
        assert not feed._urgent.is_set()
    finally:
        rec.close()
    print("a link reading that changes nothing leaves the feed gathering frames  OK")


def test_close_waiting_when_the_store_is_replaced():
    rec = Rec()
    hub = CanHub(_cfg("hist-n12"), log=LOG)
    feed = BusHistory(hub, rec.line)
    hub.history = feed
    feed.start()
    try:
        s = hub.open_session("api", "zed", "operator", "", True, None)
        assert feed.sync(5)
        old = s.history_sid
        feed.session_close(s, "bye", in_flight=1)            # (waits for a frame)
        hub._sessions.pop(s.id, None)
        assert feed.sync(5)
        assert s.id in feed._closing
        store2 = HistoryStore(rec.folder + "-2", "c-y", limit=8 << 20, kind="can",
                              pool=rec.pool)
        rec.line.store = store2                              # (switched off and on again)
        feed._close_all()
        store2.flush().result(5)
        r2 = HistoryReader(rec.folder + "-2")
        assert not [e for e in r2.iter_events(types=["session_close"]) if e.sid == old]
        store2.close()
    finally:
        feed.stop()
        rec.line.store = rec.store
        rec.close()
    print("a close waiting for frames is not written into a store that replaced the "
          "session's  OK")


def test_replay_across_clock_steps_through_the_store():
    from ser2netweb.can.history import _steady_ns
    year, hour = 365 * 86400 * 10**9, 3600 * 10**9
    clock = {"steady": _steady_ns(), "off": time.time_ns() - _steady_ns()}

    def wall():
        return clock["steady"] + clock["off"]

    d = tempfile.mkdtemp(prefix="s2n_can_steps_")
    pool = WriterPool(threads=1)
    store = HistoryStore(os.path.join(d, "c-x"), "c-x", limit=64 << 20, kind="can", pool=pool,
                         wall_ns=wall, ref_ns=lambda: clock["steady"])
    line = Line("c-x")
    line.store = store
    feed = BusHistory(_NoHub(), line, wall_ns=wall, steady_ns=lambda: clock["steady"])
    taken = {}
    seq = [0]

    def batch(n):
        out = []
        for _ in range(n):
            seq[0] += 1
            clock["steady"] += 10_000_000
            out.append(Frame(seq[0], wall(), 0, 0x100 + seq[0], 0, 1, bytes([seq[0]]), 0))
            taken[seq[0]] = clock["steady"]
        feed.frames(out)

    def hand_over():
        feed._drain()
        store.flush().result(60)

    try:
        batch(3)
        hand_over()
        clock["off"] += 5 * year     # the first clock sync of a board without a clock
        batch(3)
        hand_over()
        clock["off"] -= 2 * hour     # a wrong step back ...
        batch(2)
        hand_over()
        batch(2)                     # (taken before the next step, handed over after it)
        clock["off"] += 2 * hour     # ... corrected minutes later
        batch(1)
        hand_over()
        store.close()
        reader = HistoryReader(os.path.join(d, "c-x"))
        evs = list(reader.iter_events(types=["can_rx"]))
        assert [e.mono_ns for e in evs] == [taken[e.can_id - 0x100] for e in evs], \
            [(e.can_id, e.mono_ns, e.ts) for e in evs]
        got = list(history_frames(reader, HistoryReplaySpec.from_dict({"from": 1}),
                                  until_no=10**9, to_ns=None))
        times = [f.ts - got[0][1].ts for _k, f in got]
        assert times == [i * 10_000_000 for i in range(11)], times
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("replay through the store: timed by the steady stamps the feed hands over (a jump "
          "of 5 years, -2 h and +2 h again, frames taken before a step written after it)  OK")


def test_close_counts_results_on_their_way():
    from ser2netweb.can.scheduler import Pending, TxScheduler

    class Host:   # (without handles_handing: the scheduler gives handed() back itself)
        log = LOG

        def __init__(self):
            self.during = []

        def tx_outcomes(self, outcomes):
            # a close right now, between the take and the hand-over, counts them
            self.during.append(sched.close_session(7)[1])

    sched = TxScheduler(Host())
    now = time.time_ns()
    for i in range(3):
        sched._in_flight.append(Pending(7, TxRequest(0, 0x100 + i, 0, 1, b"\x01", 0, 0),
                                        now + 10**9, None, now))
    sched.fail_in_flight("bus-off")
    assert sched._host.during == [3], sched._host.during
    assert sched.close_session(7)[1] == 0 and not sched._handing
    # the hub hands such results to the history and gives handed() back under its lock
    bus = Bus("hist-r5")
    try:
        s, _sink = bus.session("alice")
        with bus.hub.sched._cv:
            for i in range(2):
                bus.hub.sched._in_flight.append(Pending(
                    s.id, TxRequest(0, 0x300 + i, 0, 1, b"\x03", 0, 0), now + 10**9, None,
                    now))
        bus.hub.sched.fail_in_flight("bus-off")
        assert not bus.hub.sched._handing
        assert _wait(lambda: len([e for e in bus.rec.events(types=["can_tx"])
                                  if e.can_result == "failed"]) == 2, 5)
    finally:
        bus.close()
    print("a close while failed frames are on their way to the history counts them in "
          "flight (the hub hands them over and says so under its delivery lock)  OK")


def test_loop_cache_read_in_place():
    import tracemalloc
    from ser2netweb.can.history_replay import _LoopCache
    cache = _LoopCache()
    for n in range(100_000):
        assert cache.add(n * 1000, TxRequest(0, 0x100, 0, 8, n.to_bytes(8, "little"), 0, 0))
    assert cache.ids.itemsize == cache.ends.itemsize == 4   # (26 B a classic frame)
    tracemalloc.start()
    try:
        it = cache.items(0)
        first = [next(it) for _ in range(10)]
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert first[3][1].data == (3).to_bytes(8, "little")
    assert peak < len(cache.data) // 4, (peak, len(cache.data))
    print(f"replay loop cache: read in place every loop ({peak} B to begin, "
          f"{len(cache.data)} B of data)  OK")


def test_closed_sessions_drop_their_store():
    rec = Rec()
    hub = CanHub(_cfg("hist-r8"), log=LOG)
    feed = BusHistory(hub, rec.line)
    hub.history = feed
    feed.start()
    try:
        for i in range(5):
            s = hub.open_session("api", f"u{i}", "operator", "", True, None)
            hub.close_session(s, "bye")
        assert feed.sync(5)
        store2 = HistoryStore(rec.folder + "-2", "c-y", limit=8 << 20, kind="can",
                              pool=rec.pool)
        rec.line.store = store2
        hub.open_session("api", "late", "operator", "", True, None)
        assert feed.sync(5)
        assert feed._store is store2
        entries = list(feed._closed_sessions.values())
        assert len(entries) == 5 and all(type(e[2]) is int for e in entries), entries
        assert not any(e[2] is rec.store for e in entries)
        store2.close()
    finally:
        feed.stop()
        rec.line.store = rec.store
        rec.close()
    print("closed sessions keep the generation of their store, not the store  OK")


class _Events:
    def __init__(self, events):
        self.events = events

    def iter_events(self, *_a, **_kw):
        return iter(self.events)


def test_replay_bad_times_refused():
    t0 = 1_800_000_000 * 10**9
    hour = 3600 * 10**9
    evs = [Event(1, t0, R.CAN_RX, 0, R.can_payload(0x100, 0, b"\x01")),
           Event(2, t0 + hour + 1_000_000, R.CLOCK, 0, R.json_payload({"step_ns": hour})),
           Event(3, t0 + hour + 2_000_000, R.CAN_RX, 0, R.can_payload(0x101, 0, b"\x02"))]
    got = list(history_frames(_Events(evs), HistoryReplaySpec.from_dict({"from": 1}),
                              until_no=10, to_ns=None))
    assert [k for k, _f in got] == ["rx", "rx"]   # (no stamps: the recorded times)
    assert got[1][1].ts - got[0][1].ts == hour + 2_000_000, got
    for bad in ("0001-01-01T00:00:00", "0001-01-01T00:00:00Z", "1969-12-31T23:59:59Z"):
        try:
            parse_time(bad, "from")
            raise AssertionError(f"{bad} was taken")
        except JobError as e:
            assert e.code == "bad-request", (bad, e.code)
    # the last local second of 9999: some platforms and Python versions convert it (before
    # 3.12 where the local time is UTC), others can't
    try:
        ns = parse_time("9999-12-31T23:59:59", "from")
    except JobError as e:
        assert e.code == "bad-request", e.code
    else:
        want = (dt.datetime(9999, 12, 31, 23, 59, 59) - dt.datetime(1970, 1, 1)
                - dt.datetime(9999, 12, 31, 23, 59, 59).astimezone().utcoffset())
        assert ns == (want.days * 86400 + want.seconds) * 10**9, ns

    class Refuses(dt.datetime):   # (one that can't, whatever this one does)
        error = None

        def astimezone(self, tz=None):
            raise self.error

    for error in (ValueError("year"), OverflowError("time_t"), OSError(22, "Invalid argument")):
        Refuses.error = error
        with mock.patch.object(history_replay_module, "datetime",
                               SimpleNamespace(datetime=Refuses, timezone=dt.timezone)):
            try:
                ns = parse_time("9999-12-31T23:59:59", "from")
            except JobError as e:
                assert e.code == "bad-request", (error, e.code)
            else:
                raise AssertionError(f"parse_time: not refused ({error!r}): {ns}")
    print("replay: a time the platform can't convert is a bad request  OK")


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
    test_replay_start_leaves_the_job_registry_free()
    test_frames_of_a_session_that_closes()
    test_refusals_are_bounded()
    test_event_times_are_when_they_happened()
    test_replay_streams_and_stops_at_once()
    test_asap_keeps_the_gap_between_loops()
    test_periodic_beats_that_fail_are_recorded()
    test_transmit_results_held_like_frames()
    test_replay_bad_times_refused()
    test_remote_requests_keep_their_length()
    test_transmit_results_handed_over_in_runs()
    test_closed_sessions_keep_no_buffers()
    test_refusal_after_the_close_is_not_its_frame()
    test_feed_hands_over_steady_stamps()
    test_replay_timed_by_steady_stamps()
    test_replay_across_clock_steps_through_the_store()
    test_loop_cache_is_bounded()
    test_job_limit_before_the_history_is_read()
    test_link_reading_without_change_keeps_gathering()
    test_close_waiting_when_the_store_is_replaced()
    test_close_counts_results_on_their_way()
    test_loop_cache_read_in_place()
    test_closed_sessions_drop_their_store()
    have = sys.platform.startswith("linux") and os.path.exists("/sys/class/net/vcan0")
    if not have:
        why = "not Linux" if not sys.platform.startswith("linux") else \
            "no vcan0 (the ip commands of .github/workflows/ci.yml create it)"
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
