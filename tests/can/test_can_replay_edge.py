"""Replay of CAN log files (ser2netweb/can/replay.py): the edges, on the simulated bus.

Checked: the refusals of a replay's settings (remap, max_age_ms, loops, direction, asap with
a gap, the window, a format no reader has) with their messages, and the settings as JSON
read back the same; a log file that can't be read is refused as bad-request with its name
(a .gz that holds no CAN log, a .gz that isn't gzip, one whose compressed data is broken,
one cut short before its first frame, a missing file, a file with no frame and the reason
why, CSV rows cut short), and one cut short after the start's check ends the replay as a
bad request (no internal error, no traceback); frames nobody acknowledges expire
(max_age_ms) or are flushed by an operator (counted as failed), none counted as sent; the
bus stopping while a replay waits for a step ends it ("closed"), also when it stops while
the last frame is due (that frame is never handed over); a replay stopped while it counts
its frames ends cancelled without sending any, its status naming who stopped it (and its
frames and duration as unknown, not the part counted); an upload's file and folder go
when it ends; on a slow bus no frame expires behind the others and the end waits for the
last ones; of a file still being written what it had at the start is played, not the
replay's own frames; a file that holds no frame for long is refused in time, and a stop is
seen while nothing passes the filter; a refused .gz is closed; step mode switched off during
a pause.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_replay_edge.py
"""
from __future__ import annotations

import gzip
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.can import replay as replay_module
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import open_writer
from ser2netweb.can.frame import CAN_ERR_FLAG, Frame
from ser2netweb.can.hub import CanHub
from ser2netweb.can.jobs import HubPort, JobError, JobRegistry
from ser2netweb.can.record import ContinuousTrace
from ser2netweb.can.replay import LOOPS_MAX, ReplayJob, ReplaySpec, open_log
from ser2netweb.can.sim import SimBus, SimNode

RATE = 125000
LOG = logging.getLogger("test_can_replay_edge")
T0 = 1_700_000_000_000_000_000
MS = 1_000_000


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _refused(fn, code="bad-request", text=""):
    try:
        fn()
    except JobError as e:
        assert e.code == code, (e.code, e.detail)
        assert text in e.detail, (text, e.detail)
        return e.detail
    raise AssertionError(f"no JobError {code} {text!r}")


class Env:
    def __init__(self, name, peer=True):
        self.name = name
        SimBus.discard(name)
        self.dir = tempfile.mkdtemp(prefix="s2n_can_replay_edge_")
        cfg = CanBusConfig.from_dict({"name": name, "adapter": {"backend": "sim",
                                                                "channel": name},
                                      "bus": {"bitrate": RATE, "listen_only": False},
                                      "tx": {"enabled": True}})
        self.hub = CanHub(cfg, log=LOG)
        self.hub.start()
        assert _wait(lambda: self.hub.state == "running", 5)
        self.peer = SimNode(name, "peer", RATE) if peer else None
        self.reg = JobRegistry(per_bus=8)

    def log(self, frames, name="in.log"):
        path = os.path.join(self.dir, name)
        w = open_writer("candump", path)
        w.write(frames, "can0")
        w.close()
        return path

    def replay(self, path, spec=None, cls=ReplayJob, **kw):
        return self.reg.add(cls(self.hub, spec or {}, user="op", role="operator", path=path,
                                log=LOG, **kw))

    def got(self):
        if self.peer is None:
            return []
        return [r for r in self.peer.frames() if not r.can_id & CAN_ERR_FLAG]

    def close(self):
        self.reg.cancel_bus(self.hub.bus.id)
        for j in self.reg.jobs():
            j.wait(3)
        if self.peer is not None:
            self.peer.close()
        self.hub.stop()
        SimBus.discard(self.name)
        shutil.rmtree(self.dir, ignore_errors=True)


def _frames(n, gap_ms=0, base_id=0x100):
    return [Frame(i + 1, T0 + i * gap_ms * MS, 0, base_id + (i & 0xFF), 0, 1, bytes([i & 0xFF]),
                  0) for i in range(n)]


# ------------------------------------------------------------------------ settings
def test_spec_refusals_and_json():
    for bad, text in (
            ({"remap": ["123", "456"]}, "replay.remap must map identifiers to identifiers"),
            ({"remap": {"123": 0x456}}, "replay.remap must map identifiers to identifiers"),
            ({"remap": {"123": "zz"}}, "replay.remap:"),
            ({"max_age_ms": True}, "replay.max_age_ms must be 0 to 600000"),
            ({"max_age_ms": -1}, "replay.max_age_ms must be 0 to 600000"),
            ({"max_age_ms": 600_001}, "replay.max_age_ms must be 0 to 600000"),
            ({"max_age_ms": 1.5}, "replay.max_age_ms must be 0 to 600000"),
            ({"loops": LOOPS_MAX + 1}, "replay.loops must be 0 (endless)"),
            ({"loops": True}, "replay.loops must be 0 (endless)"),
            ({"speed": 0}, "replay.speed must be between"),
            ({"direction": "both"}, "replay.direction must be all, rx or tx"),
            ({"asap": True, "gap_ms": 5}, "replay.asap and replay.gap_ms don't go together"),
            ({"start_s": 2, "end_s": 2}, "replay.end_s must be after start_s"),
            ({"ids": "xyz"}, ""),
            ({"format": "xyz"}, "replay.format must be one of candump, asc, csv, trc, pcapng, "
                                "pcap, blf (or empty: told from the file)."),
            ({"turbo": True}, "replay: unknown key(s) turbo"),
            ("fast", "replay must be an object")):
        _refused(lambda bad=bad: ReplaySpec.from_dict(bad), text=text)
    for good in (0, 600_000):
        assert ReplaySpec.from_dict({"max_age_ms": good}).max_age_ms == good
    for fmt in ("", "pcap", "blf", "candump"):
        assert ReplaySpec.from_dict({"format": fmt}).format == fmt
    assert ReplaySpec.from_dict({"max_age_ms": None}).max_age_ms == 0
    spec = ReplaySpec.from_dict({"speed": 2.5, "loops": 0, "start_s": 1, "end_s": 3,
                                 "ids": "100-1FF", "exclude": True, "remap": {"123": "18DAF110x"},
                                 "bus": "can1", "direction": "tx", "gap_ms": 4,
                                 "loop_gap_ms": 9, "step": True, "late_ms": 1, "format": "asc",
                                 "max_age_ms": 250})
    d = spec.to_dict()
    assert set(d) == set(ReplaySpec.KEYS) and d["remap"] == {"123": "18DAF110x"}
    d["remap"]["999"] = "1"
    assert spec.remap == {"123": "18DAF110x"}, "to_dict gives a copy of the remap"
    assert ReplaySpec.from_dict(spec.to_dict()) == spec
    assert spec.remap_ids() == {0x123: 0x18DAF110 | 0x80000000}
    print("settings: remap, max_age_ms, loops, speed, direction, asap+gap, window, unknown "
          "keys refused with their messages; to_dict reads back the same  OK")


# ------------------------------------------------------------------------ files
def test_unreadable_files():
    d = tempfile.mkdtemp(prefix="s2n_can_replay_files_")
    try:
        # a .gz that holds no CAN log: refused, the file closed (it can be removed)
        p = os.path.join(d, "garbage.gz")
        with open(p, "wb") as f:
            f.write(gzip.compress(b"\x00\x01 no log here " * 50))
        _refused(lambda: open_log(p), text="garbage.gz: not a CAN log file this server can read")
        os.remove(p)
        # a .gz that is no gzip at all
        p = os.path.join(d, "plain.log.gz")
        with open(p, "wb") as f:
            f.write(b"(1.000000) can0 123#00\n")
        _refused(lambda: open_log(p), text="plain.log.gz: Not a gzipped file")
        # a .gz whose compressed data is broken (zlib's error): refused as well
        packed = gzip.compress(b"".join(b"(%d.000000) can0 123#00\n" % i for i in range(5000)))
        p = os.path.join(d, "broken.log.gz")
        with open(p, "wb") as f:
            f.write(packed[:200] + bytes(x ^ 0xFF for x in packed[200:400]) + packed[400:])
        _refused(lambda: open_log(p), text="broken.log.gz: Error -3 while decompressing data")
        os.remove(p)
        # a missing file
        _refused(lambda: open_log(os.path.join(d, "gone.log")), text="gone.log:")
        # a .gz whose first frame comes after the place it was cut: the format is told from
        # the head, the first frame is not there (refused when the replay checks its source)
        body = b"# a comment line of a candump log\n" * 4000 + b"(1.000000) can0 123#00\n"
        raw = gzip.compress(body)
        p = os.path.join(d, "cut.log.gz")
        with open(p, "wb") as f:
            f.write(raw[:len(raw) // 2])
        reader = open_log(p)
        reader.close()
        hub = Env("rp-edge-files", peer=False)
        try:
            job = ReplayJob(hub.hub, {}, user="op", role="operator", path=p, log=LOG)
            _refused(job.check_source, text="cut.log.gz: Compressed file ended")
            # the whole of it: fine
            with open(p, "wb") as f:
                f.write(raw)
            job = ReplayJob(hub.hub, {}, user="op", role="operator", path=p, log=LOG)
            job.check_source()
            assert job.source_checked
            # a log with no frame: refused with the first problem the reader had
            p2 = os.path.join(d, "empty.log")
            with open(p2, "w") as f:
                f.write("(1.000000) can0 XYZ#zz\n")
            job = ReplayJob(hub.hub, {}, user="op", role="operator", path=p2, log=LOG)
            detail = _refused(job.check_source, text="empty.log: no CAN frame in it (")
            assert detail.endswith(").")
            # a CSV whose rows end before their id cell: no frame in it (the reason said)
            with open(p2, "w") as f:
                f.write("time,id,data\n1.5\n")
            job = ReplayJob(hub.hub, {}, user="op", role="operator", path=p2, log=LOG,
                            name="cut.csv")
            _refused(job.check_source, text="cut.csv: no CAN frame in it (line 2: no id cell).")
            job = ReplayJob(hub.hub, {}, user="op", role="operator", path="", log=LOG)
            _refused(job.check_source, code="not-found", text="No such file")
        finally:
            hub.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("files: a .gz with no log, not gzip, broken compressed data, cut before its first "
          "frame, a missing file, a file with no frame, CSV rows cut short: refused with the "
          "file's name and the reason  OK")


# ------------------------------------------------------------------------ the bus
def test_unacknowledged_frames_expire_or_are_flushed():
    env = Env("rp-edge-noack", peer=False)     # nobody acknowledges: nothing is ever sent
    try:
        path = env.log(_frames(6))
        job = env.replay(path, {"max_age_ms": 50})
        assert job.wait(15) and job.state == "done", job.status()
        r = job.status()["result"]
        assert r["submitted"] == 6 and r["sent"] == 0 and r["expired"] >= 1, r
        assert r["failed"] == 0 and r["refused"] == {}, r
        # an operator flushes the transmit queue: the replay's frames count as failed
        other = HubPort(env.hub, user="op2", role="operator", kind="api")
        try:
            path = env.log(_frames(4, base_id=0x200), "b.log")
            job = env.replay(path, {})
            assert _wait(lambda: job.status()["result"]["submitted"] == 4, 5), job.status()
            out = env.hub.flush(other.session)
            assert out["ok"] and out["flushed"] >= 1, out
            assert job.wait(10) and job.state == "done", job.status()
            r = job.status()["result"]
            assert r["sent"] == 0 and r["failed"] >= 1 and r["expired"] == 0, r
            assert job.history_result()["failed"] == r["failed"]
        finally:
            other.close()
    finally:
        env.close()
    print("no acknowledgement: frames expire after max_age_ms, or an operator's flush "
          "drops them (failed); none counted as sent  OK")


def test_bus_stops_while_waiting_for_a_step():
    env = Env("rp-edge-stop")
    try:
        path = env.log(_frames(3, gap_ms=10))
        job = env.replay(path, {"step": True})
        assert _wait(lambda: job.status()["result"]["frames"] == 3), job.status()
        assert job.step(1) == 1
        assert _wait(lambda: len(env.got()) == 1, 5)
        env.hub.stop()
        assert job.wait(10) and job.state == "error", job.status()
        assert job.error["code"] == "closed" and job.error["detail"] == "The CAN bus stopped."
        assert job.status()["result"]["submitted"] == 1
    finally:
        env.close()
    print("the bus stops while a replay waits for a step: it ends (closed)  OK")


class StopsDuringTheLastWait(ReplayJob):
    """The bus goes away (the hub's "closed", after an error frame on the port) while
    the replay sleeps the last moments before its last frame is due."""
    slept = 0

    def _sleep(self, seconds):
        if not self.slept:
            port = self._tx
            port.frames([Frame(1, time.time_ns(), 0, CAN_ERR_FLAG | 0x40, 0, 8, bytes(8), 0)])
            port.event("closed", {"reason": "stopped"})
        self.slept += 1
        time.sleep(seconds)


def test_bus_stops_before_the_last_frame():
    env = Env("rp-edge-last")
    try:
        for attempt in range(3):     # (a loaded machine may overrun the wait it sleeps in)
            path = env.log(_frames(2, gap_ms=300), f"two{attempt}.log")
            job = env.replay(path, cls=StopsDuringTheLastWait)
            assert job.wait(10), job.status()
            if job.slept:
                break
        assert job.slept, "the replay never slept before its last frame"
        assert job.state == "error" and job.error["code"] == "closed", job.status()
        r = job.status()["result"]
        assert r["submitted"] == 1 and r["sent"] <= 1, r
        assert r["refused"] == {} and r["failed"] == 0, r
    finally:
        env.close()
    print("the bus stops while the last frame is due: never handed over, it ends (closed); "
          "frames on the replay's own port are not counted  OK")


class StopsWhileCounting(ReplayJob):
    """A source of 10000 frames; the replay is stopped while it counts them (the first
    pass, before any is sent)."""
    yielded = 0

    def _records(self):
        for i in range(10_000):
            self.yielded += 1
            if i == 5000 and not self.total:
                self.stop("op")
            yield Frame(i + 1, T0 + i * MS, 0, 0x300, 0, 1, b"\x00", 0), True


def test_stopped_while_counting():
    env = Env("rp-edge-scan")
    try:
        path = env.log(_frames(1))            # (the source check reads the file)
        job = env.replay(path, cls=StopsWhileCounting)
        assert job.wait(10) and job.state == "cancelled", job.status()
        assert job.yielded < 10_000, "the count stopped early"
        r = job.status()["result"]
        assert r["submitted"] == 0 and r["sent"] == 0 and r["stopped_by"] == "op", r
        # (counted only in part: how many frames the file has and how long are unknown,
        # not the part counted so far)
        assert r["frames"] is None and r["duration_s"] is None, r
        assert env.got() == []
    finally:
        env.close()
    print("stopped while it counts the frames: cancelled, none sent, who stopped it said, "
          "frames and duration unknown  OK")


class _Catch(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_damaged_after_the_start():
    """A .gz cut short after its first frames: the start's check reads it well, the replay
    then ends as a bad request with the reason (no "internal" error, no traceback)."""
    env = Env("rp-edge-cut")
    catch = _Catch()
    jobs_log = logging.getLogger("ser2net.can.jobs")
    jobs_log.addHandler(catch)
    try:
        body = b"".join(b"(%d.%06d) can0 1%02X#%02X\n" % (1_700_000_000 + i // 1000, i % 1000,
                                                         i & 0xFF, i & 0xFF)
                        for i in range(20_000))
        packed = gzip.compress(body)
        path = os.path.join(env.dir, "cut.log.gz")
        with open(path, "wb") as f:
            f.write(packed[:len(packed) * 3 // 5])
        job = env.replay(path, {"asap": True})
        assert job.wait(15) and job.state == "error", job.status()
        assert job.error["code"] == "bad-request", job.error
        assert job.error["detail"].startswith("cut.log.gz: Compressed file ended"), job.error
        assert not [r for r in catch.records if r.exc_info], "no traceback in the log"
        assert env.got() == [], "it ended while it counted the frames"
    finally:
        jobs_log.removeHandler(catch)
        env.close()
    print("a .gz cut short after the start's check: the replay ends as a bad request with "
          "the reason, no traceback  OK")


def test_unreadable_lines_are_told():
    env = Env("rp-edge-lines")
    try:
        path = os.path.join(env.dir, "holes.log")
        with open(path, "w") as f:
            f.write("(1700000000.000000) can0 100#01\nnot a frame\n"
                    "(1700000000.001000) can0 101#0\n(1700000000.002000) can0 102#03\n")
        job = env.replay(path, {"asap": True, "loops": 2})
        assert job.wait(15) and job.state == "done", job.status()
        r = job.status()["result"]
        assert (r["sent"], r["unreadable"]) == (4, 2) and "line 2" in r["unreadable_first"], r
        assert "2 lines of the file could not be read" in job.summary(), job.summary()
    finally:
        env.close()
    from ser2netweb.can.history_replay import parse_time
    _refused(lambda: parse_time("9999-12-31T23:59:59-01:00", "to"), text="too large")
    print("a replay tells how many lines of its file could not be read; a time past the year "
          "9999 is refused  OK")


def test_upload_discarded_when_done():
    env = Env("rp-edge-upload")
    try:
        folder = os.path.join(env.dir, "upload-1")
        os.mkdir(folder)
        path = os.path.join(folder, "up.log")
        w = open_writer("candump", path)
        w.write(_frames(2), "can0")
        w.close()
        job = env.replay(path, {"asap": True}, name="mine.log", discard=True)
        assert job.wait(10) and job.state == "done", job.status()
        assert job.status()["result"]["file"] == "mine.log"
        assert job.history_details()["file"] == "mine.log"
        assert _wait(lambda: not os.path.exists(folder), 3), os.listdir(env.dir)
        assert [f.can_id for f in env.got()] == [0x100, 0x101]
    finally:
        env.close()
    print("an upload: replayed under its own name, its file and folder go when it ends  OK")


# ------------------------------------------------------------------------ slow buses
class SlowEnv(Env):
    """A bus of 10 kbit/s: a frame of 8 bytes takes about 15 ms."""

    def __init__(self, name):
        global RATE
        old, RATE = RATE, 10_000
        try:
            super().__init__(name)
        finally:
            RATE = old

    @staticmethod
    def frames(n):
        return [Frame(i + 1, T0 + i * MS, 0, 0x18FF0100 | 0x80000000, 0, 8,
                      i.to_bytes(8, "big"), 0) for i in range(n)]


def test_slow_bus_expires_nothing():
    # default max_age_ms (2000): 300 frames need about 4.5 s
    env = SlowEnv("rp-edge-slow")
    try:
        job = env.replay(env.log(env.frames(300)), {"asap": True})
        assert job.wait(60) and job.state == "done", job.status()
        r = job.status()["result"]
        assert (r["sent"], r["expired"], r["failed"]) == (300, 0, 0), r
        # the last frames wait long (a large max_age): the end waits for them too
        job = env.replay(env.log(env.frames(300), "b.log"), {"max_age_ms": 60_000})
        assert job.wait(60) and job.state == "done", job.status()
        r = job.status()["result"]
        assert r["sent"] == r["submitted"] == 300, r
    finally:
        env.close()
    print("a slow bus: every frame goes out, none expires behind the others, the end waits "
          "for the last ones  OK")


def test_window_follows_the_bus():
    env = Env("rp-edge-pace", peer=False)
    try:
        job = ReplayJob(env.hub, {"max_age_ms": 1000}, user="op", role="operator",
                        path=env.log(_frames(1)), log=LOG)
        job._window, job._window_max = 16, 256

        def answers(n, result, ms, waiting):
            for _ in range(n):
                job._outstanding = waiting
                job._answered(result, ms * MS)
            return job._window
        assert answers(50, "sent", 10, 0) == 16, "nothing held it back"
        assert answers(500, "sent", 10, 256) == 256, "answered at once: it grows"
        assert answers(1, "sent", 300, 100) == 128 and answers(50, "sent", 300, 100) == 128, \
            "one halving for the frames under way"
        assert answers(60, "sent", 300, 0) < 8 and answers(100, "sent", 900, 0) == 1
        # nothing goes out at all: a frame that expired says nothing about the pace
        assert answers(1, "expired", 1000, 0) == 1
        assert answers(20, "expired", 1000, 0) == 21
    finally:
        env.close()
    print("the window follows how long the frames wait for the bus  OK")


# ------------------------------------------------------------------------ the file
def test_file_still_being_written():
    env = Env("rp-edge-live")
    trace = None
    try:
        trace = ContinuousTrace(env.hub, env.hub.bus, env.dir, log=LOG)
        trace.FLUSH_S = 0.05
        trace.start()
        for i in range(20):              # (2 s: it is flushed many times while it is played)
            env.peer.send(0x100, bytes([i]))
            time.sleep(0.1)
        assert _wait(lambda: trace.describe()["frames"] == 20, 20), trace.describe()
        path = trace.files.path
        assert _wait(lambda: open_count(path) == 20, 20), open_count(path)
        job = env.replay(path)
        assert job.wait(20), f"it plays its own frames: {job.status()['result']}"
        r = job.status()["result"]
        assert job.state == "done" and r["sent"] == 20 and r["frames"] == 20, r
        assert _wait(lambda: trace.describe()["frames"] == 40, 20), trace.describe()
        assert _wait(lambda: open_count(path) == 40, 20), open_count(path)
        # a line that was cut where the file ended then is left out
        with open(path, "rb") as f:
            data = f.read()
        cut = os.path.join(env.dir, "cut.log")
        with open(cut, "wb") as f:
            f.write(data)
        with open_log(cut, size=len(data) - 5) as reader:
            assert sum(1 for _ in reader) == 39
        with open(cut, "wb") as f:
            f.write(data.rstrip(b"\n"))
        with open_log(cut, size=len(data) - 1) as reader:
            assert sum(1 for _ in reader) == 40, "the last line of a file without its end"
    finally:
        if trace is not None:
            trace.stop(5)
        env.close()
    print("a trace still being written: what it had at the start  OK")


def open_count(path):
    with open_log(path) as reader:
        return sum(1 for _ in reader)


class HeldAt(replay_module._LogFile):
    """The log file of a replay that runs, held at its AT-th read until `go` is set (a stop
    meets a replay that still reads, however fast or loaded the computer is)."""
    AT = 1000

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        if self._stop is not None:   # (not the start's look for the first frame)
            HeldAt.reads, HeldAt.there, HeldAt.go = 0, threading.Event(), threading.Event()

    def _look(self):
        if self._stop is not None:
            HeldAt.reads += 1
            if HeldAt.reads == self.AT:
                HeldAt.there.set()
                HeldAt.go.wait(30)
        super()._look()


def test_long_without_a_frame():
    env = Env("rp-edge-long")
    old = replay_module.FIRST_S
    replay_module.FIRST_S = 0.3
    try:
        # a small .gz that unpacks to very many empty lines
        p = os.path.join(env.dir, "empty.log.gz")
        with gzip.open(p, "wb") as f:
            for _ in range(20):
                f.write(b"\n" * (1 << 20))
        job = ReplayJob(env.hub, {}, user="op", role="operator", path=p, log=LOG)
        begun = time.monotonic()
        _refused(job.check_source, text="empty.log.gz: no CAN frame found in it within 0.3 s")
        took = time.monotonic() - begun
        assert took < 5, f"{took:.1f} s"
        replay_module.FIRST_S = old
        # a stop while it reads past frames its filter leaves out, or lines without any
        p = env.log(_frames(60_000), "many.log")
        first = env.log(_frames(1), "one.log")
        with open(first, "ab") as f:
            f.write(b"\n" * (4 << 20))
        for path, spec in ((p, {"ids": "7DF"}), (first, {})):
            HeldAt.there = threading.Event()
            with mock.patch.object(replay_module, "_LogFile", HeldAt):
                job = env.replay(path, spec)
                assert _wait(lambda: HeldAt.there.is_set(), 30), job.status()
            begun = time.monotonic()
            job.stop("op")
            HeldAt.go.set()
            assert job.wait(30) and job.state == "cancelled", job.status()
            took = time.monotonic() - begun
            name = os.path.basename(path)
            assert took < 1.5, f"{name}: ended {took:.1f} s after the stop"
            assert HeldAt.reads <= HeldAt.AT + replay_module.STOP_EVERY, (name, HeldAt.reads)
            assert job.status()["result"]["frames"] is None
    finally:
        replay_module.FIRST_S = old
        env.close()
    print("a file that holds no frame for long: refused in time; a stop is seen while "
          "nothing passes  OK")


def test_refused_gz_is_closed():
    env = Env("rp-edge-gz", peer=False)
    try:
        folder = os.path.join(env.dir, "up")
        os.mkdir(folder)
        p = os.path.join(folder, "none.log.gz")
        with gzip.open(p, "wb") as f:
            f.write(b"# no frame\n")
        opened = []
        real = gzip.open
        gzip.open = lambda *a, **kw: opened.append(real(*a, **kw)) or opened[-1]
        try:
            job = ReplayJob(env.hub, {}, user="op", role="operator", path=p, log=LOG)
            _refused(job.check_source, text="no CAN frame in it")
        finally:
            gzip.open = real
        assert opened and all(f.closed for f in opened), "open: Windows can't delete it"
    finally:
        env.close()
    print("a refused .gz is closed (an upload can be deleted)  OK")


# ------------------------------------------------------------------------ pause and steps
def test_pause_and_step_mode():
    env = Env("rp-edge-step")
    try:
        # step mode switched off during a pause: the pause is not added twice
        job = env.replay(env.log(_frames(40, gap_ms=50)), {"step": True})
        assert _wait(lambda: job.status()["result"]["frames"] == 40)
        assert job.step(1) == 1 and _wait(lambda: len(env.got()) == 1)
        job.pause()
        time.sleep(1.5)
        job.set_step(False)
        time.sleep(0.05)
        begun = time.monotonic()
        job.resume()
        assert _wait(lambda: len(env.got()) >= 2)
        took = time.monotonic() - begun
        assert took < 1.0, f"the next frame {took:.2f} s after the resume (50 ms in the file)"
        job.stop()
        assert job.wait(10)
        # steps not used up are gone with step mode, and with a resume
        job = env.replay(env.log(_frames(3000, gap_ms=5), "b.log"), {"step": True})
        assert _wait(lambda: job.status()["result"]["frames"] == 3000)
        job.pause()
        job.step(2500)
        job.set_step(False)
        assert job.status()["result"]["steps_waiting"] == 0
        job.step(2500)
        job.resume()
        assert job.status()["result"]["steps_waiting"] == 0
        job.pause()
        time.sleep(0.1)
        n = job.submitted
        time.sleep(0.3)
        assert job.submitted == n, "paused: nothing goes"
        job.stop()
        assert job.wait(10)
    finally:
        env.close()
    print("step mode off while paused: no second pause; left-over steps are gone  OK")


def main():
    test_spec_refusals_and_json()
    test_unreadable_files()
    test_unacknowledged_frames_expire_or_are_flushed()
    test_bus_stops_while_waiting_for_a_step()
    test_bus_stops_before_the_last_frame()
    test_stopped_while_counting()
    test_damaged_after_the_start()
    test_unreadable_lines_are_told()
    test_upload_discarded_when_done()
    test_slow_bus_expires_nothing()
    test_window_follows_the_bus()
    test_file_still_being_written()
    test_long_without_a_frame()
    test_refused_gz_is_closed()
    test_pause_and_step_mode()
    print("\nPASS: CAN replay edges")


if __name__ == "__main__":
    main()
