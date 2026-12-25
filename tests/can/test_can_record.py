"""Recordings of a CAN bus (ser2netweb/can/record.py) on the simulated bus.

Checked: the flight recorder exports the ring in every format (read back equal, a seq
range, a time window, filters, gzip) and as a job of the bus; a capture's trigger (an
identifier with a mask and a data pattern, an error frame, a bus state, an external call,
a signal condition through the hook) places its pre-trigger time from the ring and ends
after its post-trigger time or at its stop trigger, or when stopped; files rotate by size
and by time, each one readable alone; retention by age and total size per bus leaves the
files being written and the other buses' alone; a recording whose session drops frames
takes them from the ring, and what the ring no longer has is counted and said in the file
(a slow disk); below the free-space floor it pauses and goes on with a note; the files
survive the start-up pruning of an existing bus (and go with a deleted one), the hourly
maintenance applies keep_mb; the continuous trace follows the bus's record settings live
without restarting the hub; status() is JSON; a BLF recording counts the file being
written (python-can's) towards its size, so max_mb ends a BLF capture.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_record.py
"""
import asyncio
import gzip
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import storage
from ser2netweb.can import record as rec
from ser2netweb.can.backend import TxQueueFull
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.decode.dbc import MessageDef, SignalDef
from ser2netweb.can.formats import read_frames
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, Frame, TxRequest
from ser2netweb.can.hub import CanHub, CollectSink
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.record import (Capture, ExportJob, FrameFilter, TraceFiles, bus_files,
                                   export_ring, new_trace_path, prune_bus_files, signal_test)
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.state import AppState

RATE = 125000
LOG = logging.getLogger("test_can_record")
OPTIONAL = os.environ.get("SER2NETWEB_OPTIONAL_TESTS") == "1"


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _cfg(name, **extra):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": True},
         "tx": {"enabled": True}, **extra}
    return CanBusConfig.from_dict(d)


def _hub(name, **extra):
    hub = CanHub(_cfg(name, **extra), log=LOG)
    hub.reopen_s = 0.1
    hub.start()
    assert _wait(lambda: hub.state == "running", 5), hub.snapshot()
    return hub


def _send(peer, can_id, data=b"", **kw):
    for _ in range(500):
        try:
            peer.send(can_id, data, **kw)
            return
        except TxQueueFull:
            time.sleep(0.002)
    raise AssertionError("the simulated bus does not take frames")


class Ticker:
    """A peer that sends 0x100 with a counter every `period` seconds."""

    def __init__(self, peer, period=0.01, can_id=0x100):
        self.peer, self.period, self.can_id = peer, period, can_id
        self.stop = threading.Event()
        self.n = 0
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while not self.stop.is_set():
            _send(self.peer, self.can_id, self.n.to_bytes(2, "big"))
            self.n += 1
            time.sleep(self.period)

    def end(self):
        self.stop.set()
        self.t.join(2)


class Env:
    def __init__(self, name, **extra):
        self.name = name
        SimBus.discard(name)
        self.dir = tempfile.mkdtemp(prefix="s2n_can_rec_")
        self.hub = _hub(name, **extra)
        self.peer = SimNode(name, "peer", RATE)
        self.reg = JobRegistry(per_bus=8)

    def capture(self, spec, user="op", role="operator", cls=Capture):
        return self.reg.add(cls(self.hub, spec, user=user, role=role, folder=self.dir, log=LOG))

    def close(self):
        self.reg.cancel_bus(self.hub.bus.id)
        for j in self.reg.jobs():
            j.wait(3)
        self.peer.close()
        self.hub.stop()
        SimBus.discard(self.name)
        shutil.rmtree(self.dir, ignore_errors=True)


def _same(frames):
    return [(f.can_id, f.flags & 0x03, f.length, f.data) for f in frames]


def test_ring_export_every_format():
    env = Env("rec-export")
    try:
        hub, peer = env.hub, env.peer
        sent = []
        for i in range(40):
            can_id = (0x100 + i % 8) if i % 3 else (0x18DA0000 + i) | CAN_EFF_FLAG
            sent.append(can_id)
            _send(peer, can_id, bytes([i, i + 1, i + 2]))
        _send(peer, 0x123 | CAN_RTR_FLAG, length=4)
        assert _wait(lambda: len(hub.recent(0, 1000)) >= 41, 10)
        ring = hub.recent(0, 1000)
        fmts = ["candump", "asc", "csv", "trc", "pcapng"]
        try:
            import can  # noqa: F401
            fmts.append("blf")
        except ImportError:
            if OPTIONAL:
                raise
            print("SKIP BLF export: python-can is not installed")
        for fmt in fmts:
            path = os.path.join(env.dir, f"all.{fmt}")
            got = export_ring(hub, path, fmt, tag="can0")
            assert got["frames"] == len(ring) and got["missing"] == 0, (fmt, got)
            back = [r.frame for r in read_frames(path)]
            if fmt in ("candump", "csv", "trc", "pcapng", "blf"):
                assert _same(back) == _same(ring), fmt
            else:   # (ASC: the same frames; its remote requests keep their length)
                assert [f.can_id for f in back] == [f.can_id for f in ring], fmt
        # gzip, a seq range, a time window, a filter
        gz = os.path.join(env.dir, "part.log.gz")
        got = export_ring(hub, gz, "candump", after_seq=ring[4].seq, until_seq=ring[9].seq,
                          gz=True)
        with gzip.open(gz, "rb") as f:
            back = [r.frame for r in read_frames(f, "candump")]
        assert [f.seq for f in ring[5:10]] == [got["first_seq"] + i for i in range(5)]
        assert _same(back) == _same(ring[5:10]), back
        mid = ring[20].ts
        path = os.path.join(env.dir, "window.csv")
        got = export_ring(hub, path, "csv", start_ns=mid, end_ns=ring[30].ts)
        back = [r.frame for r in read_frames(path)]
        # (the frames stamped in the window: on Windows before Python 3.13 the simulated
        # frames' wall clock moves in steps of ~15 ms, so neighbours share a stamp)
        want = [f.seq for f in ring if mid <= f.ts <= ring[30].ts]
        assert ring[20].seq in want and ring[30].seq in want, want
        assert [f.seq for f in back] == want, ([f.seq for f in back], want)
        path = os.path.join(env.dir, "ids.log")
        export_ring(hub, path, "candump", filt=FrameFilter(ids="100-103"))
        back = [r.frame for r in read_frames(path)]
        assert back and all(0x100 <= f.can_id <= 0x103 for f in back)
        export_ring(hub, path, "candump", filt=FrameFilter(ids="100-103", exclude=True))
        back = [r.frame for r in read_frames(path)]
        assert back and not any(0x100 <= f.can_id <= 0x103 for f in back)
        # the export as a job of the bus: a file of the bus in its folder, JSON status
        job = env.reg.add(ExportJob(hub, {"format": "trc", "label": "flight", "last_s": 30},
                                    user="op", role="operator", folder=env.dir))
        assert job.wait(5) and job.state == "done", job.status()
        st = json.loads(json.dumps(job.status()))
        name = st["result"]["files"][0]
        assert name.startswith(f"{hub.bus.id}-flight-") and name.endswith(".trc"), name
        assert st["result"]["frames"] == len(ring) and st["kind"] == "export"
        assert [f["name"] for f in bus_files(env.dir, hub.bus.id)] == [name]
        # a viewer may download (into a file of its own), not save on the server
        try:
            env.reg.add(ExportJob(hub, {}, user="v", role="viewer", folder=env.dir))
            raise AssertionError("a viewer saved an export")
        except JobError as e:
            assert e.code == "not-allowed", e.code
        import io
        out = io.BytesIO()
        job = env.reg.add(ExportJob(hub, {"format": "pcapng"}, user="v", role="viewer",
                                    out=out))
        assert job.wait(5) and job.state == "done" and out.getvalue()[:4] == b"\x0a\x0d\x0d\x0a"
        for bad in ({"format": "xls"}, {"format": "blf", "gzip": True}, {"nope": 1},
                    {"filter": {"ids": "zz"}}):
            try:
                rec.ExportSpec.from_dict(bad)
                raise AssertionError(bad)
            except JobError as e:
                assert e.code in ("bad-request", "unavailable"), (bad, e.code)
    finally:
        env.close()
    print("ring export: every format reads back equal; gzip, seq range, time window, id "
          "filter; as a job of the bus (operators save, viewers download)  OK")


class RingStub:
    """What export_ring reads of a hub: its ring (seq 1, 2, ...)."""

    def __init__(self, frames):
        self.frames = frames

    def recent(self, after, count):
        return [f for f in self.frames if f.seq > after][:count]


def test_file_times_count_from_the_first_frame():
    from ser2netweb.can.frame import Frame
    old = time.time_ns() - 5 * 10**9            # frames of 5 s ago, 100 ms apart
    frames = [Frame(i + 1, old + i * 100_000_000 + 123_456, 0, 0x100 + i, 0, 1, bytes([i]), 0)
              for i in range(5)]
    hub = RingStub(frames)
    d = tempfile.mkdtemp(prefix="s2n_can_times_")

    def same_times(path, what):
        back = [r.frame.ts for r in read_frames(path)]
        assert len(back) == len(frames), (what, back)
        off = [b - f.ts for b, f in zip(back, frames)]
        assert all(abs(x) < 1000 for x in off), (what, off)   # (the formats keep µs)

    try:
        for fmt in ("asc", "trc", "candump", "csv", "pcapng"):
            path = os.path.join(d, f"ring.{fmt}")
            assert export_ring(hub, path, fmt)["frames"] == 5
            same_times(path, fmt)
            # a window from before the ring's first frame: a note comes before that frame
            path = os.path.join(d, f"window.{fmt}")
            assert export_ring(hub, path, fmt, start_ns=old - 10**9)["frames"] == 5
            same_times(path, f"{fmt} with a note first")
            if fmt in ("asc", "trc", "candump"):
                with open(path, "rb") as f:
                    data = f.read()
                before = data[:data.index(b"the ring held frames from seq 1")]
                assert read_frames(io.BytesIO(before), fmt) == [], data   # (no frame yet)
        # nothing to export: a file with its header only
        path = os.path.join(d, "empty.asc")
        assert export_ring(RingStub([]), path, "asc")["frames"] == 0
        assert read_frames(path) == []
        # a recording's file that begins with a note (frames lost before its first frame)
        for fmt in ("asc", "trc"):
            files = TraceFiles(d, "tbus", fmt, fmt)
            files.lost(3, "a test")
            files.write(frames)
            files.close()
            path = os.path.join(d, files.files[0])
            with open(path, encoding="utf-8") as f:
                assert "3 frame(s) of the bus not recorded here (a test)" in f.read()
            same_times(path, f"{fmt} recording with a note first")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("file times: ASC and TRC count from the first frame, also when a note comes "
          "before it (an export of the ring, a recording)  OK")


def test_trigger_pre_and_post():
    env = Env("rec-trigger")
    try:
        tick = Ticker(env.peer, 0.01)
        time.sleep(1.0)
        cap = env.capture({"label": "assert", "pre_s": 0.4, "post_s": 0.4,
                           "start": {"kind": "frame", "can_id": "321", "mask": "7FF",
                                     "data": "AA00", "data_mask": "FF0F"}})
        assert cap.status()["result"]["phase"] == "armed"
        time.sleep(0.3)
        _send(env.peer, 0x321, b"\xBB\x00")      # the wrong data: not a trigger
        _send(env.peer, 0x322, b"\xAA\x00")      # the wrong id
        time.sleep(0.2)
        assert cap.status()["result"]["phase"] == "armed", cap.status()
        _send(env.peer, 0x321, b"\xAA\xF0\x01")  # data AA, then F0 in the masked nibble
        t = time.time_ns()
        assert cap.wait(5), cap.status()
        tick.end()
        st = cap.status()
        r = st["result"]
        assert st["state"] == "done" and r["end_reason"] == "post-trigger time over", st
        assert r["trigger"]["kind"] == "frame" and "321" in r["trigger"]["detail"]
        frames = [x.frame for x in read_frames(os.path.join(env.dir, r["files"][0]))]
        trig = int(r["trigger"]["ts"])
        assert any(f.can_id == 0x321 and f.data[:1] == b"\xAA" for f in frames)
        assert not any(f.can_id == 0x322 for f in frames if f.ts > trig)
        first, last = frames[0].ts, frames[-1].ts
        assert 0.3e9 <= trig - first <= 0.45e9, (trig - first) / 1e9
        assert 0.3e9 <= last - trig <= 0.45e9, (last - trig) / 1e9
        assert abs(trig - t) < 0.2e9
        assert r["pre_frames"] >= 25 and r["lost"] == 0 and r["frames"] == len(frames)
        assert r["pre_from_ring"] == 0.4
        seqs = [f.seq for f in frames]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs), "in order, no doubles"
        # any identifier with a data pattern: a remote request (no data) leaves it armed
        cap = env.capture({"label": "rtr", "post_s": 0, "start": {"kind": "frame",
                                                                  "data": "7F"}})
        _send(env.peer, 0x123 | CAN_RTR_FLAG, length=8)
        time.sleep(0.3)
        st = cap.status()
        assert st["state"] == "running" and st["result"]["phase"] == "armed", st
        _send(env.peer, 0x124, b"\x7f\x01")
        assert cap.wait(5) and cap.state == "done", cap.status()
        assert cap.status()["result"]["trigger"]["seq"] > 0
    finally:
        env.close()
    print("trigger: id/mask + data/mask, pre-trigger time from the ring, post-trigger time, "
          "in order without doubles; a remote request against a data pattern  OK")


def test_stop_trigger_manual_external():
    env = Env("rec-stop")
    try:
        tick = Ticker(env.peer, 0.01)
        time.sleep(0.5)
        # at once, until a stop trigger, 0.2 s after it
        cap = env.capture({"stop": {"kind": "frame", "can_id": "7FF"}, "post_s": 0.2})
        time.sleep(0.4)
        _send(env.peer, 0x7FF, b"\x01")
        assert cap.wait(5), cap.status()
        r = cap.status()["result"]
        assert cap.state == "done" and r["end_reason"] == "stop trigger", r
        frames = [x.frame for x in read_frames(os.path.join(env.dir, r["files"][0]))]
        stop_ts = int(r["stop_trigger"]["ts"])
        assert any(f.can_id == 0x7FF for f in frames)
        assert 0.1e9 <= frames[-1].ts - stop_ts <= 0.3e9
        assert r["trigger"]["kind"] == "manual"
        # by hand: from now until stop()
        cap = env.capture({"label": "hand"})
        time.sleep(0.3)
        cap.stop("op")
        assert cap.wait(5) and cap.state == "done", cap.status()
        r = cap.status()["result"]
        assert r["end_reason"] == "stopped by op" and r["frames"] >= 10, r
        # external: armed until fire(), whose moment the pre-trigger time counts from
        cap = env.capture({"start": {"kind": "external"}, "pre_s": 0.2, "post_s": 0.2})
        time.sleep(0.5)
        assert cap.status()["result"]["phase"] == "armed"
        when = time.time_ns() - 100_000_000
        cap.fire("test", "by hand", ts=when)
        assert cap.wait(5), cap.status()
        r = cap.status()["result"]
        frames = [x.frame for x in read_frames(os.path.join(env.dir, r["files"][0]))]
        assert r["trigger"]["detail"] == "test: by hand" and int(r["trigger"]["ts"]) == when
        assert 0.15e9 <= when - frames[0].ts <= 0.25e9, (when - frames[0].ts) / 1e9
        assert 0.1e9 <= frames[-1].ts - when <= 0.3e9
        # cancelled: what it wrote is kept; armed and never triggered: ends by arm_timeout_s
        cap = env.capture({})
        time.sleep(0.2)
        cap.cancel()
        assert cap.wait(5) and cap.state == "cancelled"
        assert os.path.isfile(os.path.join(env.dir, cap.status()["result"]["files"][0]))
        cap = env.capture({"start": {"kind": "frame", "can_id": "555"}, "arm_timeout_s": 0.3})
        assert cap.wait(5) and cap.state == "done"
        assert cap.status()["result"]["end_reason"] == "not triggered"
        assert cap.status()["result"]["files"] == [] and cap.summary()
        # only its user or an admin
        cap = env.capture({})
        try:
            env.reg.cancel(cap.id, "other", "operator")
            raise AssertionError("another user cancelled it")
        except JobError as e:
            assert e.code == "not-allowed"
        assert env.reg.cancel(cap.id, "boss", "admin")
        tick.end()
        # a viewer may not capture; nor on a stopped bus
        try:
            env.capture({}, role="viewer")
            raise AssertionError("a viewer captured")
        except JobError as e:
            assert e.code == "not-allowed"
    finally:
        env.close()
    print("capture: stop trigger + post time, by hand, external fire() with its moment, "
          "cancel keeps the file, arm timeout, only its user or an admin  OK")


def test_error_state_signal_triggers():
    env = Env("rec-errors")
    try:
        hub = env.hub
        err = env.capture({"start": {"kind": "error", "classes": ["no-ack"]}, "post_s": 0.1})
        state = env.capture({"start": {"kind": "state", "states": ["error-passive"]},
                             "post_s": 0.1, "label": "passive"})
        time.sleep(0.2)
        env.peer.close()       # alone on the bus: its frame is never acknowledged
        s = hub.open_session("api", "op", "operator", "", True, CollectSink())
        hub.submit(s, [TxRequest(0, 0x7FF, 0, 0, b"", 0, 0)])
        assert err.wait(5) and state.wait(5), (err.status(), state.status())
        hub.flush(s)
        hub.close_session(s)
        r = err.status()["result"]
        assert "no-ack" in r["trigger"]["detail"], r
        frames = [x.frame for x in read_frames(os.path.join(env.dir, r["files"][0]))]
        assert any(f.can_id & CAN_ERR_FLAG for f in frames)
        r = state.status()["result"]
        assert r["trigger"]["detail"] == "bus state error-passive", r
        # a signal condition, through the hook the signals give
        try:
            env.capture({"start": {"kind": "signal", "signal": {"message": "M"}}})
            raise AssertionError("a signal trigger without signals")
        except JobError as e:
            assert e.code == "unavailable", e.code
        msg = MessageDef(0x120, False, "Engine", 2,
                         signals=[SignalDef("rpm", 0, 16, scale=0.5)])

        class Index:
            def find(self, can_id):
                return msg if can_id == 0x120 else None

            def __len__(self):
                return 1

        class Signals:
            index = Index()

            def message(self, name):
                if name != "Engine":
                    from ser2netweb.can.signals import SignalsError
                    raise SignalsError("unknown-message", "no such message")
                return msg

        rec.set_signal_hook(lambda bus_id, cond: signal_test(Signals(), cond))
        try:
            for bad in ({"message": "Gear", "signal": "x"}, {"message": "Engine", "signal": "x"},
                        {"message": "Engine", "signal": "rpm", "op": "~"}):
                try:
                    env.capture({"start": {"kind": "signal", "signal": bad}})
                    raise AssertionError(bad)
                except JobError as e:
                    assert e.code == "bad-request", (bad, e.code)
            peer = SimNode(env.name, "peer2", RATE)
            cap = env.capture({"start": {"kind": "signal", "signal": {
                "message": "Engine", "signal": "rpm", "op": ">", "value": 3000}}, "post_s": 0.1})
            for raw in (1000, 4000, 7000):          # 500, 2000, 3500 rpm
                _send(peer, 0x120, raw.to_bytes(2, "little"))
            assert cap.wait(5), cap.status()
            assert cap.status()["result"]["trigger"]["detail"] == "Engine.rpm = 3500"
            peer.close()
        finally:
            rec.set_signal_hook(None)
    finally:
        env.close()
    print("triggers: an error frame of a class, a bus state entered, a signal condition "
          "(and its refusals)  OK")


def test_rotation():
    env = Env("rec-rotate")
    tick = None
    try:
        tick = Ticker(env.peer, 0.004)
        cap = env.capture({"label": "rot", "rotate_mb": 0.002})
        # (as long as 3 files take: the ticker's pace is the system's - Windows' Python 3.10
        # sleeps a whole 15.6 ms timer tick, a quarter of the frames, 2 files in 1.5 s)
        assert _wait(lambda: len(cap.status()["result"].get("files", ())) >= 3, 30), \
            cap.status()
        cap.stop()
        assert cap.wait(5)
        r = cap.status()["result"]
        assert len(r["files"]) >= 3, r["files"]
        total = []
        for name in r["files"]:
            frames = [x.frame for x in read_frames(os.path.join(env.dir, name))]
            assert frames, name
            total += frames
        assert len(total) == r["frames"] and r["lost"] == 0
        counts = [int.from_bytes(f.data, "big") for f in total]   # (candump keeps no seq)
        assert counts == list(range(counts[0], counts[0] + len(counts))), counts
        assert all(n.startswith(f"{env.hub.bus.id}-rot-") for n in r["files"])
        # by time, gzip-compressed
        cap = env.capture({"label": "timed", "rotate_minutes": 0.01, "gzip": True,
                           "format": "asc"})
        time.sleep(1.6)
        cap.stop()
        assert cap.wait(5)
        r = cap.status()["result"]
        assert len(r["files"]) >= 2 and all(n.endswith(".asc.gz") for n in r["files"]), r
        for name in r["files"]:
            with gzip.open(os.path.join(env.dir, name), "rb") as f:
                assert read_frames(f, "asc")
    finally:
        if tick is not None:   # (before its peer leaves the bus: it would die sending)
            tick.end()
        env.close()
    print("rotation: by size (each file readable alone, no frame missing), by time, gzip  OK")


def test_blf_size():
    try:
        import can  # noqa: F401
    except ImportError:
        if OPTIONAL:
            raise
        print("SKIP BLF recording size: python-can is not installed")
        return
    d = tempfile.mkdtemp(prefix="s2n_can_blf_")
    try:
        files = TraceFiles(d, "bus1", "size", "blf")
        files.write([Frame(i, 1_700_000_000_000_000_000 + i * 1000, 0, 0x100, 0, 8,
                           i.to_bytes(8, "big"), 0) for i in range(20_000)])
        # (python-can's count: what its file has, and the frames it keeps to compress)
        assert files.size > 0 and files.size >= os.path.getsize(files.path), files.size
        files.close()
        assert files.size == os.path.getsize(os.path.join(d, files.files[0])), files.size
    finally:
        shutil.rmtree(d, ignore_errors=True)
    env = Env("rec-blf-size")
    try:
        tick = Ticker(env.peer, 0.002)
        cap = env.capture({"label": "blfmax", "format": "blf", "max_mb": 0.004})
        assert cap.wait(10), cap.status()
        r = cap.status()["result"]
        assert r["end_reason"] == "max_mb reached" and r["bytes"] > 0, r
        tick.end()
    finally:
        env.close()
    print("BLF: the file being written counts (python-can's size), max_mb ends a capture  OK")


def test_retention():
    d = tempfile.mkdtemp(prefix="s2n_can_ret_")
    try:
        now = time.time()

        def make(bid, label, age_days, size):
            path = new_trace_path(d, bid, label, "candump", ts_ns=int((now - age_days * 86400) * 1e9))
            with open(path, "wb") as f:
                f.write(b"x" * size)
            os.utime(path, (now - age_days * 86400, now - age_days * 86400))
            return os.path.basename(path)

        old = make("aaa", "trace", 10, 100)
        mid = make("aaa", "trace", 3, 1000)
        new = make("aaa", "trace", 1, 1000)
        busy = make("aaa", "trace", 0, 1000)
        other = make("bbb", "trace", 30, 5000)
        gone = prune_bus_files(d, "aaa", max_age_s=7 * 86400, now=now,
                               busy=(os.path.join(d, busy),))
        assert gone == [old], gone
        gone = prune_bus_files(d, "aaa", max_bytes=2500, now=now, busy=(os.path.join(d, busy),))
        assert gone == [mid], gone
        names = [f["name"] for f in bus_files(d, "aaa")]
        assert names == [new, busy] and os.path.exists(os.path.join(d, other))
        gone = prune_bus_files(d, "aaa", max_bytes=10, now=now, busy=(os.path.join(d, busy),))
        assert gone == [new] and [f["name"] for f in bus_files(d, "aaa")] == [busy]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("retention: by age, by total size (oldest first), the file being written and other "
          "buses' files stay  OK")


class SlowFiles(TraceFiles):
    delay = 0.15

    def write(self, frames):
        time.sleep(self.delay)
        super().write(frames)


def _slow_capture(port_frames):
    class Slow(Capture):
        PORT_FRAMES = port_frames

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            f = self.files
            self.files = SlowFiles(f.folder, f.bus_id, f.label, f.fmt, bus_tag=f.bus_tag)
    return Slow


def _burst(peer, n, can_id=0x200):
    for i in range(n):
        _send(peer, can_id, i.to_bytes(4, "big"))


def test_loss_with_a_slow_disk():
    # a small ring: what the session drops is gone too -> counted and said in the file
    env = Env("rec-loss", record={"ring_frames": 300})
    try:
        cap = env.capture({"label": "slow"}, cls=_slow_capture(40))
        time.sleep(0.2)
        _burst(env.peer, 1500)
        assert _wait(lambda: env.hub.recent(0, 1) and
                     env.hub.recent(0, 1000)[-1].data == (1499).to_bytes(4, "big"), 20)
        time.sleep(0.5)
        cap.stop()
        assert cap.wait(20), cap.status()
        r = cap.status()["result"]
        path = os.path.join(env.dir, r["files"][0])
        frames = [x.frame for x in read_frames(path)]
        with open(path, encoding="utf-8") as f:
            notes = [ln for ln in f if ln.startswith("#")]
        assert r["lost"] > 0 and r["port_dropped"] > 0, r
        assert notes and "not recorded" in notes[0], notes
        assert sum(int(ln.split()[2]) for ln in notes) == r["lost"], (notes, r["lost"])
        counts = [int.from_bytes(f.data, "big") for f in frames]   # (candump keeps no seq)
        span = counts[-1] - counts[0] + 1
        assert counts == sorted(counts) and len(frames) == r["frames"], r
        assert r["frames"] + r["lost"] == span, (r, span)
    finally:
        env.close()
    # a big ring: what the session drops comes from the ring, nothing is lost
    env = Env("rec-recover")
    try:
        cap = env.capture({"label": "slow"}, cls=_slow_capture(40))
        time.sleep(0.2)
        _burst(env.peer, 800)
        time.sleep(1.0)
        cap.stop()
        assert cap.wait(20), cap.status()
        r = cap.status()["result"]
        frames = [x.frame for x in read_frames(os.path.join(env.dir, r["files"][0]))]
        assert r["lost"] == 0 and r["recovered"] > 0 and r["port_dropped"] > 0, r
        bursts = [f for f in frames if f.can_id == 0x200]
        assert [int.from_bytes(f.data, "big") for f in bursts] == list(range(800))
    finally:
        env.close()
    print("loss: a slow disk and a small ring -> counted and noted in the file (frames + "
          "lost = the span); a big ring fills the gaps, nothing lost  OK")


def test_low_space_pause():
    env = Env("rec-space")
    real = storage.check_space
    full = threading.Event()
    full.set()

    def check(path, resuming=False):
        if full.is_set():
            raise storage.LowSpace(28, "the disk is almost full (test)")
        return real(path, resuming)

    storage.check_space = check
    try:
        tick = Ticker(env.peer, 0.01)
        cap = env.capture({"label": "space"})
        cap.RETRY_S = 0.2
        assert _wait(lambda: cap.status()["result"]["paused"], 5), cap.status()
        time.sleep(0.4)
        full.clear()
        assert _wait(lambda: not cap.status()["result"]["paused"]
                     and cap.status()["result"]["frames"] > 5, 5), cap.status()
        cap.stop()
        assert cap.wait(5)
        tick.end()
        r = cap.status()["result"]
        path = os.path.join(env.dir, r["files"][0])
        with open(path, encoding="utf-8") as f:
            text = f.read()
        assert r["lost"] > 10 and "the disk was almost full meanwhile" in text, (r, text[:300])
    finally:
        storage.check_space = real
        env.close()
    print("free space: below the floor a capture pauses (counting), goes on with a note  OK")


def _state(d, config):
    return AppState(ConfigStore(os.path.join(d, "config.json")), AppConfig.from_dict(config))


def test_files_survive_pruning_and_maintenance():
    d = tempfile.mkdtemp(prefix="s2n_can_prune_")
    try:
        st = _state(d, {"mappings": [], "can_buses": [
            {"id": "busa", "name": "A", "adapter": {"backend": "sim", "channel": "x"},
             "record": {"keep_mb": 0.003}}]})
        folder = st.can.traces_dir
        os.makedirs(folder)
        kept = []
        for i, label in enumerate(("trace", "capture", "export")):
            path = new_trace_path(folder, "busa", label, "candump",
                                  ts_ns=time.time_ns() - (3 - i) * 10**9)
            with open(path, "wb") as f:
                f.write(b"(1.0) can0 123#00\n" * 100)   # 1.8 KB each
            os.utime(path, (time.time() - 3 + i, time.time() - 3 + i))
            kept.append(os.path.basename(path))
        orphan = new_trace_path(folder, "gone1", "trace", "candump")
        open(orphan, "wb").close()
        st.prune_mapping_logs()
        st.prune_orphan_traces()
        assert sorted(os.listdir(folder)) == sorted(kept + [os.path.basename(orphan)])
        st.can.prune_files()
        assert sorted(os.listdir(folder)) == sorted(kept), "a deleted bus's files go"
        # the hourly maintenance: keep_mb 0.003 holds the newest file only
        loop = asyncio.new_event_loop()
        try:
            gone = loop.run_until_complete(st.can.run_trace_maintenance())
        finally:
            loop.close()
        assert gone == 2 and os.listdir(folder) == [kept[-1]], os.listdir(folder)
        files = st.can.records.files("busa")
        assert [f["name"] for f in files] == [kept[-1]] and not files[0]["writing"]
        deleted, failed = st.can.records.delete_files("busa", [kept[-1], "nope"])
        assert deleted == [kept[-1]] and failed == [("nope", "Trace file not found")]
        # no CAN bus: nothing is made
        st2 = _state(os.path.join(d, "two"), {"mappings": []})
        loop = asyncio.new_event_loop()
        try:
            assert loop.run_until_complete(st2.can.run_trace_maintenance()) == 0
        finally:
            loop.close()
        assert not os.path.exists(st2.can.traces_dir)
    finally:
        for name in list(logging.root.manager.loggerDict):
            if name.startswith("ser2net"):
                for h in list(logging.getLogger(name).handlers):
                    h.close()
                    logging.getLogger(name).removeHandler(h)
        shutil.rmtree(d, ignore_errors=True)
    print("files: the start-up pruning keeps an existing bus's traces (a deleted bus's go), "
          "the hourly maintenance applies keep_mb, list and delete  OK")


def test_uploads_still_coming_stay():
    from ser2netweb.can.replay import discard_upload
    d = tempfile.mkdtemp(prefix="s2n_can_up_")
    try:
        st = _state(d, {"mappings": [], "can_buses": [
            {"id": "busu", "name": "U", "adapter": {"backend": "sim", "channel": "u"}}]})
        records = st.can.records
        root = os.path.join(st.can.data_path("busu"), "replay")
        os.makedirs(os.path.join(root, "left"))       # left by a crash
        a = records.upload_path("busu", "a.log")
        assert not os.path.exists(os.path.join(root, "left")), "a crash's upload goes"
        with open(a, "wb") as f:                       # A's upload is still coming ...
            f.write(b"(1.000000) can0 123#00\n")
            b = records.upload_path("busu", "b.log")   # ... when B starts one
            f.write(b"(1.100000) can0 123#01\n")
        assert os.path.isfile(a) and os.path.isdir(os.path.dirname(b)), os.listdir(root)
        discard_upload(b)                              # B's client went away
        c = records.upload_path("busu", "c.log")
        assert os.path.isfile(a) and not os.path.exists(os.path.dirname(b))
        # A's replay can't start (the bus does not run): its upload goes, and is not
        # kept as one still coming
        try:
            records.replay("busu", a, {}, user="op", role="operator", discard=True)
            raise AssertionError("replayed on a bus that does not run")
        except JobError as e:
            assert e.code == "stopped", e.code
        assert not os.path.exists(os.path.dirname(a))
        assert records.prune_uploads("busu") == 0
        assert os.listdir(root) == [os.path.basename(os.path.dirname(c))]
    finally:
        for name in list(logging.root.manager.loggerDict):
            if name.startswith("ser2net"):
                for h in list(logging.getLogger(name).handlers):
                    h.close()
                    logging.getLogger(name).removeHandler(h)
        shutil.rmtree(d, ignore_errors=True)
    print("uploads: one still coming stays while another starts (a crash's goes), a failed "
          "one is forgotten  OK")


def test_continuous_trace_follows_the_settings():
    name = "rec-cont"
    SimBus.discard(name)
    d = tempfile.mkdtemp(prefix="s2n_can_cont_")
    bus = {"id": "cont1", "name": "Cont", "adapter": {"backend": "sim", "channel": name},
           "bus": {"bitrate": RATE, "listen_only": False},
           "record": {"trace": True, "format": "candump", "rotate_mb": 1}}
    st = _state(d, {"mappings": [], "can_buses": [bus]})
    peer = SimNode(name, "peer", RATE)

    async def main():
        can = st.can
        await can.apply(st.config.can_buses)
        hub = can.hub("cont1")
        assert hub is not None and _wait(lambda: hub.state == "running", 5)
        for i in range(20):
            _send(peer, 0x300, bytes([i]))
        await asyncio.sleep(1.2)
        status = can.status("cont1")
        assert status["trace"]["state"] == "running" and status["trace"]["frames"] >= 20, status
        first = status["trace"]["file"]
        assert first.startswith("cont1-trace-") and first.endswith(".log")
        # another format: the same hub, a new file
        st.config.can_buses[0].record.format = "csv"
        done = await can.apply(st.config.can_buses)
        assert done.updated == ["Cont"] and can.hub("cont1") is hub, done
        for i in range(5):
            _send(peer, 0x301, bytes([i]))
        await asyncio.sleep(1.2)
        status = can.status("cont1")
        assert status["trace"]["file"].endswith(".csv"), status["trace"]
        # off: the file is closed, the hub still the same
        st.config.can_buses[0].record.trace = False
        await can.apply(st.config.can_buses)
        assert can.hub("cont1") is hub and "trace" not in can.status("cont1")
        names = sorted(os.listdir(can.traces_dir))
        frames = [x.frame for x in read_frames(os.path.join(can.traces_dir, first))]
        assert [f.data[0] for f in frames if f.can_id == 0x300] == list(range(20))
        assert len(names) == 2, names
        # a new ring size still starts the hub afresh
        st.config.can_buses[0].record.ring_frames = 5000
        done = await can.apply(st.config.can_buses)
        assert done.restarted == ["Cont"] and can.hub("cont1") is not hub
        await can.stop_all()

    try:
        asyncio.run(main())
    finally:
        peer.close()
        SimBus.discard(name)
        for lname in list(logging.root.manager.loggerDict):
            if lname.startswith("ser2net"):
                for h in list(logging.getLogger(lname).handlers):
                    h.close()
                    logging.getLogger(lname).removeHandler(h)
        shutil.rmtree(d, ignore_errors=True)
    print("continuous trace: on with the bus, a new format live (same hub, new file), off, a "
          "new ring size restarts the hub  OK")


def test_trace_retention_spares_files_in_use():
    # keep_mb holds less than one trace file: each new file of the trace deletes the older
    # files of the bus, but not a running capture's file nor the file a replay reads
    name = "rec-inuse"
    SimBus.discard(name)
    d = tempfile.mkdtemp(prefix="s2n_can_inuse_")
    bus = {"id": "inuse1", "name": "InUse", "adapter": {"backend": "sim", "channel": name},
           "bus": {"bitrate": RATE, "listen_only": False}, "tx": {"enabled": True},
           "record": {"trace": True, "format": "candump", "rotate_mb": 0.01, "keep_mb": 0.003}}
    st = _state(d, {"mappings": [], "can_buses": [bus]})
    peer = SimNode(name, "peer", RATE)

    async def until(predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, "timed out"
            await asyncio.sleep(0.02)

    async def main():
        can = st.can
        folder = can.traces_dir
        os.makedirs(folder, exist_ok=True)
        old = new_trace_path(folder, "inuse1", "old", "candump", ts_ns=time.time_ns() - 3600 * 10**9)
        with open(old, "w") as f:
            f.write("".join(f"({1700000000 + i}.000000) can0 123#{i:02X}\n" for i in range(3)))
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        await can.apply(st.config.can_buses)
        hub = can.hub("inuse1")
        assert hub is not None and _wait(lambda: hub.state == "running", 5)
        trace = can.extras("inuse1").trace
        replay = can.records.replay("inuse1", old, {"loops": 0, "gap_ms": 20}, user="op",
                                    role="operator")
        cap = can.records.capture("inuse1", {"label": "keep"}, user="op", role="operator")
        _send(peer, 0x300, b"\x00")
        await until(lambda: cap.files.path)
        captured = cap.files.path
        for i in range(1500):
            _send(peer, 0x301, bytes([i % 256]) * 8)
        await until(lambda: len(trace.files.files) >= 4)
        await asyncio.sleep(0.3)
        names = os.listdir(folder)
        assert os.path.basename(captured) in names, ("the capture's file went", names)
        assert os.path.basename(old) in names, ("the replayed file went", names)
        assert trace.files.files[0] not in names, ("retention did nothing", names)
        assert replay.state == "running" and replay.status()["result"]["loop"] > 1, \
            replay.status()
        cap.stop()
        replay.stop()
        assert cap.wait(5) and cap.state == "done" and replay.wait(5), cap.status()
        assert cap.status()["result"]["frames"] >= 1501
        await can.stop_all()

    try:
        asyncio.run(main())
    finally:
        peer.close()
        SimBus.discard(name)
        for lname in list(logging.root.manager.loggerDict):
            if lname.startswith("ser2net"):
                for h in list(logging.getLogger(lname).handlers):
                    h.close()
                    logging.getLogger(lname).removeHandler(h)
        shutil.rmtree(d, ignore_errors=True)
    print("trace retention at a new file: a running capture's file and a replayed file stay, "
          "the older trace files go  OK")


def test_spec_and_trigger_parsing():
    t = rec.Trigger.from_dict({"kind": "frame", "can_id": "18DAF110x", "data": "02 10"})
    test = t.frame_test("x")
    from ser2netweb.can.frame import Frame
    hit = Frame(1, 0, 0, 0x18DAF110 | CAN_EFF_FLAG, 0, 3, b"\x02\x10\x03", 0)
    assert test(hit) and not test(hit._replace(can_id=0x18DAF111 | CAN_EFF_FLAG))
    assert not test(hit._replace(can_id=0x18DAF110 | CAN_EFF_FLAG | CAN_RTR_FLAG))
    assert not test(hit._replace(length=1, data=b"\x02"))
    # any identifier with a data pattern: a remote request (a length, no data) is no match
    test = rec.Trigger.from_dict({"kind": "frame", "data": "7F"}).frame_test("x")
    assert test(Frame(1, 0, 0, 0x123, 0, 1, b"\x7f", 0))
    assert test(Frame(1, 0, 0, 0x123 | CAN_RTR_FLAG, 0, 8, b"", 0)) is None
    for bad in ({"kind": "nope"}, {"kind": "frame", "can_id": "800"},
                {"kind": "frame", "data": "01", "data_mask": "0102"},
                {"kind": "error", "classes": ["boom"]}, {"kind": "state", "states": ["sleepy"]},
                {"kind": "serial", "mapping": "a-b", "pattern": "x"},
                {"kind": "serial", "mapping": "m1", "pattern": "(", "regex": True},
                {"kind": "signal"}, {"kind": "frame", "extra": 1}):
        try:
            rec.Trigger.from_dict(bad)
            raise AssertionError(bad)
        except JobError as e:
            assert e.code == "bad-request", bad
    spec = rec.CaptureSpec.from_dict({"label": "a/b c", "start": {"kind": "external"},
                                      "post_s": 2})
    assert spec.label == "a_b_c" and json.loads(json.dumps(spec.to_dict()))["post_s"] == 2
    assert rec.safe_label("../..", "x") == "x" and rec.safe_label("ok-1.2", "x") == "ok-1.2"
    print("specs: triggers and captures from JSON, refusals, safe labels  OK")


if __name__ == "__main__":
    test_spec_and_trigger_parsing()
    test_retention()
    test_file_times_count_from_the_first_frame()
    test_ring_export_every_format()
    test_trigger_pre_and_post()
    test_stop_trigger_manual_external()
    test_error_state_signal_triggers()
    test_rotation()
    test_blf_size()
    test_loss_with_a_slow_disk()
    test_low_space_pause()
    test_files_survive_pruning_and_maintenance()
    test_uploads_still_coming_stay()
    test_continuous_trace_follows_the_settings()
    test_trace_retention_spares_files_in_use()
    print("\nPASS: CAN recordings")
