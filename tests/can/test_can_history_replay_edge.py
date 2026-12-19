"""Replay of the CAN traffic history (ser2netweb/can/history_replay.py): the edges, with a
stand-in for the history's reader (records made with history.records, a block index) and
the simulated bus.

Checked: times as ns, digits or RFC 3339 and every kind of value that is no time (with its
message); the settings' refusals (not an object, a session that is no number, neither a
start nor a session, an end before the start) and their JSON read back the same; the
history's frames stop at the record number fixed at the start, when the replay is stopped,
and at a deadline (flagged as stopped); a replay refused when the server keeps no history,
when the bus has none (also when having the store write what it collected fails), for a
session the history no longer has; a replay whose window leaves no frame ends as a bad
request after its first loop; loops larger than the loop cache read the history again and
send every frame each time; the preview: its refusals, a failing flush, a count cut short
by its time budget.

Pure Python on the simulated bus (no sockets). Run:
python3 tests/can/test_can_history_replay_edge.py
"""
from __future__ import annotations

import datetime
import logging
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.can import history_replay as HR
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import CAN_EFF_FLAG
from ser2netweb.can.history_replay import (HistoryReplayJob, HistoryReplaySpec, history_frames,
                                           history_name, parse_time, preview)
from ser2netweb.can.hub import CanHub
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.history import records as R
from ser2netweb.history.records import Event

RATE = 125000
LOG = logging.getLogger("test_can_history_replay_edge")
T0 = 1_760_000_000 * 10**9      # (in the past: a replay ends its range at "now")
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


def _rx(no, ts, can_id=0x100, data=b"\x01"):
    return Event(no, ts, R.CAN_RX, 0, R.can_payload(can_id, 0, data))


def _tx(no, ts, sid, can_id=0x300, data=b"\x02", result="ok"):
    return Event(no, ts, R.CAN_TX, sid, R.can_tx_payload(result, can_id, 0, data))


class Reader:
    """A stand-in for history.reader.HistoryReader: the records given, one block of them
    in the index, the sessions given."""

    def __init__(self, events, sessions=None, segments=True):
        self.events = list(events)
        self.sessions = dict(sessions or {})
        self.has_segments = segments
        self.iterations = 0

    def usage(self):
        return {"segments": 1 if self.has_segments else 0, "records": len(self.events)}

    def session_table(self):
        return self.sessions

    def iter_events(self, from_ns=None, to_ns=None, session=None, types=None):
        self.iterations += 1
        for ev in self.events:
            if from_ns is not None and ev.ts < from_ns or to_ns is not None and ev.ts > to_ns:
                continue
            yield ev

    def segments(self):
        evs = self.events
        block = SimpleNamespace(min_ts=evs[0].ts, max_ts=evs[-1].ts, first_no=evs[0].no,
                                last_no=evs[-1].no, nrec=len(evs))
        return [SimpleNamespace(blocks=[block])]


# ------------------------------------------------------------------------ settings
def test_times_and_settings():
    assert parse_time(None, "from") is None and parse_time("", "to") is None
    assert parse_time(0, "from") == 0 and parse_time(" 123 ", "from") == 123
    utc = datetime.datetime(2027, 1, 15, 8, 0, 0, 123000, tzinfo=datetime.timezone.utc)
    assert parse_time("2027-01-15T08:00:00.123Z", "from") == int(utc.timestamp()) * 10**9 + \
        123_000_000
    assert parse_time("2027-01-15T11:00:00+03:00", "from") == \
        parse_time("2027-01-15T08:00:00z", "from") == int(utc.timestamp()) * 10**9
    local = datetime.datetime(2027, 1, 15, 8, 0, 0).astimezone()
    assert parse_time("2027-01-15T08:00:00", "from") == int(local.timestamp()) * 10**9, \
        "without an offset: local time"
    for bad, text in ((True, "replay.from must be a time."), (1.5, "replay.from must be a time."),
                      ([1], "replay.from must be a time."),
                      (-1, "replay.from must not be before 1970."),
                      ("yesterday", "replay.from: 'yesterday' is not a time (ns since 1970")):
        _refused(lambda bad=bad: parse_time(bad, "from"), text=text)
    _refused(lambda: HistoryReplaySpec.from_dict(None), text="replay.from (a time) or "
             "replay.session is needed")
    _refused(lambda: HistoryReplaySpec.from_dict([1]), text="replay must be an object.")
    _refused(lambda: HistoryReplaySpec.from_dict({"from": 1, "format": "asc"}),
             text="replay: unknown key(s) format.")
    for bad in (True, -1, "2", 1.0):
        _refused(lambda bad=bad: HistoryReplaySpec.from_dict({"session": bad}),
                 text="replay.session must be a session number")
    _refused(lambda: HistoryReplaySpec.from_dict({"from": 10, "to": 10}),
             text="replay.to must be after replay.from.")
    spec = HistoryReplaySpec.from_dict({"from": 5, "session": None})
    assert spec.session == 0 and spec.direction == "all"
    spec = HistoryReplaySpec.from_dict({"session": 7})
    assert spec.direction == "tx", "a session's own frames"
    spec = HistoryReplaySpec.from_dict({"from": "1000", "to": 2000, "session": 3,
                                        "direction": "all", "speed": 2, "loops": 4,
                                        "remap": {"100": "200"}, "ids": "100-1FF"})
    d = spec.to_dict()
    assert d["from"] == 1000 and d["to"] == 2000 and d["session"] == 3
    assert "bus" not in d and "format" not in d and "from_ns" not in d
    assert d["remap"] == {"100": "200"} and d["remap"] is not spec.remap
    assert HistoryReplaySpec.from_dict(d) == spec
    assert history_name(spec) == "history 1970-01-01T00:00:00.000Z .. " \
        "1970-01-01T00:00:00.000Z, session 3"
    assert history_name(HistoryReplaySpec.from_dict({"session": 2})) == "history, session 2"
    assert history_name(HistoryReplaySpec.from_dict({"from": T0})).endswith(".. now")
    print("settings: times (ns, digits, RFC 3339 with offsets) and what is no time; not an "
          "object, bad sessions, no start, an end before the start; JSON reads back  OK")


def test_history_frames_bounds():
    evs = [_rx(i + 1, T0 + i * MS, 0x100 + (i & 0x7F)) for i in range(600)]
    spec = HistoryReplaySpec.from_dict({"from": 1})
    got = list(history_frames(Reader(evs), spec, until_no=10, to_ns=None))
    assert [f.seq for _k, f in got] == list(range(1, 11)), "up to the record number fixed"
    got = list(history_frames(Reader(evs), spec, until_no=10_000, to_ns=None,
                              stop=lambda: True))
    assert len(got) == HR.STOP_EVERY - 1, len(got)
    stopped = [False]
    got = list(history_frames(Reader(evs), spec, until_no=10_000, to_ns=None,
                              deadline=time.monotonic() - 1, stopped=stopped))
    assert len(got) == HR.STOP_EVERY - 1 and stopped == [True]
    stopped = [False]
    got = list(history_frames(Reader(evs), spec, until_no=10_000, to_ns=None,
                              deadline=time.monotonic() + 60, stopped=stopped,
                              stop=lambda: False))
    assert len(got) == 600 and stopped == [False]
    # a session's frames: its own sent ones; another session's, failed ones and received
    # ones are skipped (direction tx)
    evs = [_rx(1, T0), _tx(2, T0 + MS, 5), _tx(3, T0 + 2 * MS, 6),
           _tx(4, T0 + 3 * MS, 5, result="expired"),
           Event(5, T0 + 4 * MS, R.CAN_RX, 0, b"\x01")]     # too short: no identifier
    got = list(history_frames(Reader(evs), HistoryReplaySpec.from_dict({"session": 5}),
                              until_no=100, to_ns=None))
    assert [(k, f.seq) for k, f in got] == [("skip", 1), ("tx", 2), ("skip", 3), ("skip", 4)]
    print("history frames: up to the record number fixed at the start, a stop and a "
          "deadline looked at every STOP_EVERY records; a session's own frames  OK")


# ------------------------------------------------------------------------ the job
class Env:
    def __init__(self, name):
        self.name = name
        SimBus.discard(name)
        cfg = CanBusConfig.from_dict({"name": name, "adapter": {"backend": "sim",
                                                                "channel": name},
                                      "bus": {"bitrate": RATE, "listen_only": False},
                                      "tx": {"enabled": True}})
        self.hub = CanHub(cfg, log=LOG)
        self.hub.start()
        assert _wait(lambda: self.hub.state == "running", 5)
        self.peer = SimNode(name, "peer", RATE)
        self.reg = JobRegistry(per_bus=8)

    def job(self, spec, reader, flush=None):
        return HistoryReplayJob(self.hub, spec, user="op", role="operator", reader=reader,
                                flush=flush, log=LOG, key="c-test")

    def close(self):
        self.reg.cancel_bus(self.hub.bus.id)
        for j in self.reg.jobs():
            j.wait(3)
        self.peer.close()
        self.hub.stop()
        SimBus.discard(self.name)


def test_job_refusals():
    env = Env("hr-edge-refuse")
    try:
        evs = [_rx(i + 1, T0 + i * MS) for i in range(5)]
        _refused(env.job({"from": T0}, None).check_source, code="unavailable",
                 text="This server keeps no traffic history.")
        flushed = []

        def failing_flush():
            flushed.append(1)
            raise TimeoutError("the store is busy")
        _refused(env.job({"from": T0}, Reader(evs, segments=False), failing_flush).check_source,
                 code="not-found", text="This CAN bus has no traffic history.")
        assert flushed == [1], "the store was asked to write"
        _refused(env.job({"session": 9}, Reader(evs, sessions={1: {}})).check_source,
                 code="not-found", text="no session 9 (any more)")
        # nothing in the range would be sent: refused at the start
        _refused(env.job({"from": T0, "ids": "7FF"}, Reader(evs)).check_source,
                 text="No frame of the traffic history's range would be sent")
        # the flush fails, the records are there: it goes on
        job = env.job({"from": T0}, Reader(evs), failing_flush)
        job.check_source()
        assert job.name.startswith("history ") and job._until_no == 5
        # the to time in the future is "now" at the start
        job = env.job({"from": T0, "to": time.time_ns() + 3600 * 10**9}, Reader(evs))
        job.check_source()
        assert job._to_ns <= time.time_ns()
    finally:
        env.close()
    print("job refusals: no history kept, none for the bus (a failing flush ignored), a "
          "session gone, nothing that would be sent  OK")


def test_window_leaves_nothing():
    env = Env("hr-edge-window")
    try:
        evs = [_rx(i + 1, T0 + i * MS) for i in range(5)]
        job = env.reg.add(env.job({"from": T0, "start_s": 100}, Reader(evs)))
        assert job.wait(10) and job.state == "error", job.status()
        assert job.error["code"] == "bad-request" and \
            job.error["detail"].startswith("No frame of the traffic history's range"), job.error
        r = job.status()["result"]
        assert r["submitted"] == 0 and r["frames"] == 0 and r["estimated"] is False, r
    finally:
        env.close()
    print("a window that leaves no frame: it ends as a bad request after its first loop  OK")


def test_loops_larger_than_the_cache():
    env = Env("hr-edge-cache")
    old = HR.LOOP_CACHE_BYTES
    HR.LOOP_CACHE_BYTES = 200        # (a few frames: the loop does not fit)
    try:
        evs = [_rx(i + 1, T0 + i * MS, 0x1ABCDE0 | CAN_EFF_FLAG, bytes([i] * 8))
               for i in range(20)]
        reader = Reader(evs)
        job = env.reg.add(env.job({"from": T0, "loops": 3, "asap": True}, reader))
        assert job.wait(20) and job.state == "done", job.status()
        r = job.status()["result"]
        assert r["sent"] == 60 and r["frames"] == 20 and r["loop"] == 3, r
        assert job._uncached and job._cache is None
        assert reader.iterations >= 4, "read again for every loop (and the start's check)"
        got = [f for f in env.peer.frames() if f.can_id & CAN_EFF_FLAG]
        assert len(got) == 60 and [f.data[0] for f in got[:20]] == list(range(20))
        assert [f.data for f in got[20:40]] == [f.data for f in got[:20]] == \
            [f.data for f in got[40:]]
    finally:
        HR.LOOP_CACHE_BYTES = old
        env.close()
    print("loops larger than the loop cache: the history is read again each loop, every "
          "frame sent each time  OK")


def test_preview_edges():
    evs = [_rx(i + 1, T0 + i * MS, 0x100 + i % 3) for i in range(600)]

    def failing_flush():
        raise OSError("disk gone")
    spec = HistoryReplaySpec.from_dict({"from": T0})
    out = preview(Reader(evs), spec, flush=failing_flush)
    assert out["frames"] == 600 and out["complete"] is True and out["distinct_ids"] == 3
    assert out["ids"][0] == {"id": "100", "count": 200}
    _refused(lambda: preview(Reader(evs, segments=False), spec), code="not-found",
             text="This CAN bus has no traffic history.")
    _refused(lambda: preview(Reader(evs), HistoryReplaySpec.from_dict({"session": 4})),
             code="not-found", text="The traffic history has no session 4 (any more).")
    out = preview(Reader(evs), spec, budget_s=-1)
    assert out["complete"] is False and out["frames"] == HR.STOP_EVERY - 1, out
    later = HistoryReplaySpec.from_dict({"from": T0, "to": time.time_ns() + 10**12})
    assert int(preview(Reader(evs), later)["to"]) <= time.time_ns()
    print("preview: no history, a session gone, a failing flush ignored, a count cut short "
          "by its budget (not complete)  OK")


def main():
    test_times_and_settings()
    test_history_frames_bounds()
    test_job_refusals()
    test_window_leaves_nothing()
    test_loops_larger_than_the_cache()
    test_preview_edges()
    print("\nPASS: CAN history replay edges")


if __name__ == "__main__":
    main()
