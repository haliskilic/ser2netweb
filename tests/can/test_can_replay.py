"""Replay of CAN log files into a bus (ser2netweb/can/replay.py) on the simulated bus.

Checked: frames go out at the file's times (each gap and the whole run within a generous
tolerance: absolute deadlines, no drift), twice as fast at speed 2, loops, step mode (a
frame only on request), pause and resume, a window (start/end offsets), an identifier
filter and remapping, fixed gaps, rx-only, error frames never sent, gzip-compressed files;
refused at start when transmission is not allowed (tx off, listen-only, a viewer, somebody
else's transmit lock) and ended when it is switched off while it runs; late frames are
counted; a file that is no log is refused; status() is JSON.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_replay.py
"""
import copy
import gzip
import json
import logging
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import open_writer
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, F_TX, Frame
from ser2netweb.can.hub import CanHub
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.replay import ReplayJob, ReplaySpec
from ser2netweb.can.sim import SimBus, SimNode

RATE = 125000
LOG = logging.getLogger("test_can_replay")
T0 = 1_700_000_000_000_000_000
MS = 1_000_000


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _ms(a, b):
    """Milliseconds from frame a to frame b, on the clock of the node that received them
    (perf_counter: precise everywhere; the frames' wall-clock time stamps move in ~15.6 ms
    steps on Windows before Python 3.13, which made a 30 ms gap measure 2 or 46 ms)."""
    return (b.hw - a.hw) / MS


def _late(got, gap_ms):
    """How late (ms) each frame came against a plan of one frame every gap_ms, the plan
    placed by the frame that came least late: a frame sent late (a wait that overslept, a
    runner that stalled) makes the gap after it short, which no gap-by-gap check allows
    for, while a replay that drifts or bunches frames up shows here as lateness."""
    offsets = [_ms(got[0], g) - i * gap_ms for i, g in enumerate(got)]
    first = min(offsets)
    return [round(o - first, 1) for o in offsets]


def _settled(count, quiet=0.3, timeout=5.0):
    """count() once it has not changed for `quiet` seconds (a frame the adapter had taken
    before a replay ended may still be on its way to the peer)."""
    deadline = time.monotonic() + timeout
    last, since = count(), time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(0.02)
        now = count()
        if now != last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= quiet:
            break
    return last


def _cfg(name, **over):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False}, "tx": {"enabled": True}}
    for k, v in over.items():
        d[k] = {**d.get(k, {}), **v}
    return CanBusConfig.from_dict(d)


class Env:
    def __init__(self, name, **over):
        self.name = name
        SimBus.discard(name)
        self.dir = tempfile.mkdtemp(prefix="s2n_can_replay_")
        self.hub = CanHub(_cfg(name, **over), log=LOG)
        self.hub.start()
        assert _wait(lambda: self.hub.state == "running", 5)
        self.peer = SimNode(name, "peer", RATE)
        self.reg = JobRegistry(per_bus=8)

    def log(self, frames, name="in.log", fmt="candump", gz=False):
        path = os.path.join(self.dir, name)
        out = gzip.open(path, "wb") if gz else path
        w = open_writer(fmt, out)
        w.write(frames, "can0")
        w.close()
        if gz:
            out.close()
        return path

    def replay(self, path, spec=None, user="op", role="operator", cls=ReplayJob):
        return self.reg.add(cls(self.hub, spec or {}, user=user, role=role, path=path, log=LOG))

    def got(self, since=0, ids=None):
        out = [r for r in self.peer.frames()[since:] if not r.can_id & CAN_ERR_FLAG]
        return [r for r in out if ids is None or r.can_id in ids]

    def close(self):
        self.reg.cancel_bus(self.hub.bus.id)
        for j in self.reg.jobs():
            j.wait(3)
        self.peer.close()
        self.hub.stop()
        SimBus.discard(self.name)
        shutil.rmtree(self.dir, ignore_errors=True)


def _frames(n, gap_ms, base=0x200, start=T0):
    return [Frame(i + 1, start + i * gap_ms * MS, 0, base + i % 4, 0, 2, bytes([i, 0]), 0)
            for i in range(n)]


def test_timing_speed_loops():
    env = Env("replay-time")
    try:
        path = env.log(_frames(20, 50))
        job = env.replay(path)
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got()
        assert len(got) == 20, len(got)
        # each at its time. (On Windows a timed wait, and time.sleep before Python 3.11, can end
        # ~16 ms late, and a busy machine holds one or two up for longer: the next ones make up
        # for it)
        off = [_ms(got[0], g) - 50 * i for i, g in enumerate(got)]
        away = [round(x - sorted(off)[10], 1) for x in off]
        assert min(away) >= -25 and sum(x > 25 for x in away) <= 2, away
        total = _ms(got[0], got[-1])
        assert abs(total - 950) <= 50, total          # no drift over the run
        st = json.loads(json.dumps(job.status()))
        r = st["result"]
        assert r["sent"] == 20 and r["submitted"] == 20 and r["frames"] == 20, r
        assert r["lag_max_ms"] is not None and r["duration_s"] == 0.95, r
        assert st["kind"] == "replay" and st["state"] == "done" and st["summary"]
        assert [g.data[0] for g in got] == list(range(20))
        # speed 2: half the time; 3 loops
        n = len(env.peer.frames())
        job = env.replay(path, {"speed": 2.0})
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got(n)
        total = _ms(got[0], got[-1])
        assert len(got) == 20 and abs(total - 475) <= 50, total
        n = len(env.peer.frames())
        job = env.replay(env.log(_frames(5, 20), "short.log"),
                         {"loops": 3, "loop_gap_ms": 100})
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got(n)
        assert [g.data[0] for g in got] == list(range(5)) * 3, [g.data[0] for g in got]
        loop_gap = _ms(got[4], got[5])
        low, high = (80, 160) if os.name != "nt" else (55, 160)     # (a wait's lateness)
        assert low <= loop_gap <= high, loop_gap
        assert job.status()["result"]["loop"] == 3
    finally:
        env.close()
    print("timing: each gap and the whole run as in the file (no drift), speed 2, loops with "
          "a gap  OK")


def test_step_pause_resume():
    env = Env("replay-step")
    try:
        path = env.log(_frames(10, 30))
        job = env.replay(path, {"step": True})
        time.sleep(0.5)
        assert env.got() == [] and job.status()["result"]["step_mode"]
        job.step(2)
        assert _wait(lambda: len(env.got()) == 2, 10)
        time.sleep(0.3)
        assert len(env.got()) == 2, "only the frames asked for"
        job.step(1)
        assert _wait(lambda: len(env.got()) == 3, 10)
        job.set_step(False)              # the rest at the file's times from the next one on
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got()
        assert len(got) == 10
        # (the next one goes at once, the rest at the file's times from it: the plan, not
        # each gap, which one frame sent late makes short)
        late = _late(got[3:], 30)
        # (a busy Windows runner held one frame back 59 ms once, the next ones caught up;
        # the rest sent at once, by the plan from before the steps, would be 180 ms late)
        bound = 30 if os.name != "nt" else 120
        assert max(late) <= bound, (late, [_ms(a, b) for a, b in zip(got[3:], got[4:])])
        # pause and resume: the plan moves by the pause
        n = len(env.peer.frames())
        job = env.replay(env.log(_frames(20, 30), "p.log"))
        assert _wait(lambda: len(env.got(n)) >= 5, 10)
        job.pause()
        time.sleep(0.1)
        held = len(env.got(n))
        assert job.status()["result"]["paused"]
        time.sleep(0.5)
        assert len(env.got(n)) == held, "nothing while paused"
        job.step(1)                       # a step while paused
        assert _wait(lambda: len(env.got(n)) == held + 1, 10)
        job.resume()
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got(n)
        assert [g.data[0] for g in got] == list(range(20))
        assert _ms(got[0], got[-1]) >= 570 + 400, "the pause added to the run"
        # stop: the rest is dropped, it ends cancelled
        n = len(env.peer.frames())
        job = env.replay(env.log(_frames(200, 20), "s.log"))         # 4 s
        assert _wait(lambda: len(env.got(n)) >= 5, 10), job.status()
        job.stop("op")
        assert job.wait(15) and job.state == "cancelled", job.status()
        sent = _settled(lambda: len(env.got(n)))
        time.sleep(0.3)
        assert 0 < sent < 200 and len(env.got(n)) == sent, (sent, len(env.got(n)))
        assert job.status()["result"]["stopped_by"] == "op"
    finally:
        env.close()
    print("control: step mode (a frame on request), back to timed, pause + a step + resume, "
          "stop  OK")


def test_window_filter_remap_gap():
    env = Env("replay-filter")
    try:
        frames = _frames(20, 10)
        frames[3] = frames[3]._replace(can_id=CAN_ERR_FLAG | 0x80, data=bytes(8), length=8)
        frames[5] = frames[5]._replace(flags=F_TX)                  # sent by the logger
        frames[7] = frames[7]._replace(can_id=0x18DAF110 | CAN_EFF_FLAG)
        path = env.log(frames)
        # offsets: frames 5..14 (50 .. 140 ms); only 200-201 and the extended one; 201 -> 301
        job = env.replay(path, {"start_s": 0.05, "end_s": 0.14, "ids": "200-201, 18DAF110x",
                                "remap": {"201": "301", "18DAF110x": "7E0"},
                                "direction": "rx"})
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got()
        ids = [(g.can_id, g.data[0]) for g in got]
        assert ids == [(0x7E0, 7), (0x200, 8), (0x301, 9), (0x200, 12), (0x301, 13)], ids
        assert job.status()["result"]["skipped"] > 0
        # fixed gaps, the time stamps ignored; a gzip-compressed file
        n = len(env.peer.frames())
        slow = [f._replace(ts=T0 + i * 1000 * MS) for i, f in enumerate(_frames(6, 1))]
        job = env.replay(env.log(slow, "slow.log.gz", gz=True), {"gap_ms": 40})
        assert job.wait(15) and job.state == "done", job.status()
        got = env.got(n)
        total = _ms(got[0], got[-1])
        assert len(got) == 6 and 150 <= total <= 260, total
        # an error frame alone: nothing to send
        try:
            env.replay(env.log(frames[3:4], "err.log"))
            job = env.reg.jobs()[-1]
        except JobError:
            raise AssertionError("refused at start") from None
        assert job.wait(15) and job.state == "error" and job.error["code"] == "bad-request", \
            job.status()
    finally:
        env.close()
    print("selection: start/end offsets, id filter, remapping, rx only, error frames never "
          "sent, fixed gaps, gzip  OK")


def test_policy_refusals():
    env = Env("replay-policy")
    try:
        path = env.log(_frames(30, 20))
        # transmission off
        bus = copy.deepcopy(env.hub.bus)
        bus.tx.enabled = False
        assert env.hub.update(bus)
        try:
            env.replay(path)
            raise AssertionError("replayed with transmission off")
        except JobError as e:
            assert e.code == "tx-disabled", e.code
        bus = copy.deepcopy(bus)
        bus.tx.enabled = True
        assert env.hub.update(bus)
        # a viewer; somebody else's transmit lock
        try:
            env.replay(path, role="viewer")
            raise AssertionError("a viewer replayed")
        except JobError as e:
            assert e.code == "not-allowed", e.code
        env.hub.lock_take("alice", "tx", 60)
        try:
            env.replay(path, user="bob")
            raise AssertionError("replayed under another user's lock")
        except JobError as e:
            assert e.code == "locked", e.code
        job = env.replay(path, {}, user="alice")
        assert job.wait(15) and job.state == "done", ("the lock holder may", job.status())
        env.hub.lock_release("alice")
        # switched off while it runs: it ends with that code
        job = env.replay(path, {"loops": 0})
        time.sleep(0.3)
        bus = copy.deepcopy(env.hub.bus)
        bus.tx.enabled = False
        assert env.hub.update(bus)
        assert job.wait(15) and job.state == "error", job.status()
        assert job.error["code"] == "tx-disabled", job.error
        # listen-only
        env2 = Env("replay-listen", bus={"listen_only": True})
        try:
            try:
                env2.replay(env2.log(_frames(3, 10)))
                raise AssertionError("replayed listen-only")
            except JobError as e:
                assert e.code == "listen-only", e.code
        finally:
            env2.close()
        # no such file, not a log
        for bad, code in ((os.path.join(env.dir, "nope.log"), "not-found"),):
            try:
                env.replay(bad)
                raise AssertionError(bad)
            except JobError as e:
                assert e.code == code, e.code
        junk = os.path.join(env.dir, "junk.bin")
        with open(junk, "wb") as f:
            f.write(b"\x00\x01garbage" * 10)
        try:
            env.replay(junk)
            raise AssertionError("replayed garbage")
        except JobError as e:
            assert e.code == "bad-request", e.code
        for bad in ({"speed": 0}, {"loops": -1}, {"direction": "up"}, {"remap": {"1": "zz"}},
                    {"end_s": 1, "start_s": 2}, {"what": 1}):
            try:
                ReplaySpec.from_dict(bad)
                raise AssertionError(bad)
            except JobError as e:
                assert e.code == "bad-request", bad
    finally:
        env.close()
    print("policy: refused with tx off, a viewer, another user's lock, listen-only; ends "
          "when tx goes off; bad files and specs refused  OK")


class LateJob(ReplayJob):
    @staticmethod
    def _sleep(seconds):
        time.sleep(seconds + 0.03)    # a timer that oversleeps


def test_late_frames_reported():
    env = Env("replay-late")
    try:
        job = env.replay(env.log(_frames(10, 10)), {"late_ms": 5}, cls=LateJob)
        assert job.wait(15) and job.state == "done", job.status()
        r = job.status()["result"]
        assert r["late"] >= 5 and r["max_late_ms"] > 5, r
        assert r["sent"] == 10, "late, not dropped"
    finally:
        env.close()
    print("late frames: counted with the worst lateness, still sent  OK")


def test_faster_than_the_bus():
    # 10000 frames/s into a bus that takes ~1000/s, through a session queue of 40 (a window
    # of 20): the replay falls behind its plan and must hand the overdue frames over a
    # window at a time, not all at once (the queue would refuse most of them)
    env = Env("replay-behind", tx={"session_queue": 40})
    try:
        frames = [Frame(i + 1, T0 + i * 100_000, 0, 0x200 + i % 4, 0, 8, bytes([i % 256]) * 8, 0)
                  for i in range(600)]
        job = env.replay(env.log(frames), {"late_ms": 5})
        assert job.wait(20) and job.state == "done", job.status()
        r = job.status()["result"]
        assert r["refused"] == {} and r["sent"] == 600 and r["expired"] == 0, r
        assert r["late"] > 300, r
        got = env.got()
        assert [g.data[0] for g in got] == [i % 256 for i in range(600)], len(got)
    finally:
        env.close()
    print("behind the plan: overdue frames go a window at a time, late and all sent (none "
          "refused queue-full)  OK")


if __name__ == "__main__":
    test_timing_speed_loops()
    test_step_pause_resume()
    test_window_filter_remap_gap()
    test_policy_refusals()
    test_late_frames_reported()
    test_faster_than_the_bus()
    print("\nPASS: CAN replay")
