"""CAN load with the traffic history on (the performance regression check of 3.6.0): a
SocketCAN hub on vcan0 records every frame a sender process puts on vcan0 at a high rate.

Meanwhile a session of the hub sends a periodic frame every PERIODIC_MS (its echoes are
CAN_TX records) and sessions open and close every CHURN_S.

Checked: no frame unaccounted: every frame the hub saw is a CAN_RX or CAN_TX record or is
counted in a GAP (records + gaps == the hub's rx + tx + dropped; a last marker frame brings
the kernel's count of frames it dropped at the end of a burst, which SocketCAN reports only
with the next frame read); every frame the sender sent is in the history once (its counter
in the data) unless a GAP counts it; the periodic sender's echoes are CAN_TX "ok" of its
session; every churned session is opened and closed in the history. Nothing is checked
against a clock: on a shared machine or runner timings depend on everything else that runs.
Printed for information: the hub's delivery latency (kernel time stamp to a session's sink)
with and without the history, and the longest stretches of CPU time the history's threads
(the CAN feed, the writer) ran between two points where they let the GIL go (StretchProbe;
thread CPU time, which also counts GIL-free work such as zlib, and garbage collections).

The hub's own traffic (TX_CASES): a session sends at 500 and at 9000 frames/s (as a replay
as fast as possible or a gateway would); every frame it queued is one CAN_TX record with the
result the session counted (ok; expired when the transmit path fell behind on a busy machine),
none had to be taken from the ring (the feed keeps up with transmit results), no GAP, and the
feed's queue stays below TX_PEAK. Printed: frames/s, history bytes/s on disk, CPU of this process (hub, feed and writer
threads), the compression ratio, the latency percentiles, the stretches.

A classic frame of 8 bytes takes about 111 bits on the wire (no stuffing; up to 135 with
the worst stuffing): 1 Mbit/s full load is about 9000 such frames per second. vcan has no
bit rate, so the sender's pace is the load. The default run is short (CI); with --long it
runs the matrix of the report (1 Mbit/s full load of 8-byte frames for 30 s, short frames
at the highest frame rate of 1 Mbit/s, and as fast as vcan and the sender go).

Linux with vcan0 only (CI makes vcan0 / vcan1; locally run it in a network namespace that
has them): prints a SKIP line otherwise (set SER2NETWEB_VCAN_TESTS=1 to fail instead). Run: python3 tests/can/test_can_history_load.py
[--long [--case=N]]
"""
import logging
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import envvars
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import TxRequest
from ser2netweb.can.history import BREATHE_S, BusHistory, attach
from ser2netweb.can.hub import CanHub
from ser2netweb.history import records as R
from ser2netweb.history.manager import Line
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

LOG = logging.getLogger("test_can_history_load")
OPT_IN = envvars.get("SER2NETWEB_VCAN_TESTS") == "1"
TRACED = "coverage" in sys.modules

# the sender: n frames at `rate` per second (0: as fast as it goes), `size` data bytes, the
# frame's number in its first 4 bytes, identifiers 0x100..0x1FF
SENDER = r"""
import socket, struct, sys, time
n, rate, size = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
s = socket.socket(29, socket.SOCK_RAW, 1)
s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
s.bind(("vcan0",))
fill = bytes(range(8))[4:size] if size > 4 else b""
chunk = max(1, rate // 1000) if rate else 256
t0 = time.monotonic()
i = 0
while i < n:
    for _ in range(min(chunk, n - i)):
        data = (i.to_bytes(4, "little") + fill)[:size]
        while True:
            try:
                s.send(struct.pack("=IBBBB8s", 0x100 + (i & 0xFF), size, 0, 0, 0, data))
                break
            except BlockingIOError:
                time.sleep(0.0005)
            except OSError as e:
                if e.errno != 105:   # ENOBUFS: the queue of vcan0 is full, try again
                    raise
                time.sleep(0.0005)
        i += 1
    if rate:
        delay = t0 + i / rate - time.monotonic()
        if delay > 0:
            time.sleep(delay)
print(f"{time.monotonic() - t0:.3f}")
"""


class LatencySink:
    """A session's sink in the hub's reader thread: the delay from each frame's kernel time
    stamp to its delivery."""

    def __init__(self):
        self.delays: list[int] = []

    def frames(self, batch):
        now = time.time_ns()
        self.delays.extend(now - f.ts for f in batch)

    def event(self, kind, data):
        pass


def _pct(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(p * len(s)))] / 1e6


def _sender_seen(hub) -> int:
    """Frames of the sender (identifiers 0x100..0x1FF, the marker 0x7FF) the hub saw or
    the layer below dropped."""
    ids = hub.ids()
    seen = sum(r["count"] for r in ids if 0x100 <= r["can_id"] <= 0x1FF or r["can_id"] == 0x7FF)
    return seen + hub.snapshot()["totals"]["dropped"]


def _wait_seen(hub, count: int, timeout: float) -> None:
    """Until the hub saw `count` frames of the sender."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _sender_seen(hub) < count:
        time.sleep(0.05)


PERIODIC_MS = 10         # the hub's own periodic sender (its echoes: CAN_TX)
CHURN_S = 0.1            # a session opened and closed this often during a run
TX_CASES = ((500, 2.0), (9000, 2.0))   # the hub's own traffic: (frames/s, seconds)
TX_PEAK = 5000           # the feed's queue (queued + held) during them, at most


class StretchProbe:
    """CPU time (time.thread_time) the history's threads run between two points where they
    let the GIL go: the writer's turns (HistoryStore._work) split where its _breathe really
    slept, the CAN feed's passes (BusHistory._drain) split where its _breathe really slept.
    That is what a waking reader thread may wait for (up to the switch interval) whatever
    else the machine runs."""

    def __init__(self) -> None:
        self.stretches: dict[str, list[float]] = {"writer": [], "feed": []}
        self._mark = threading.local()
        self._saved: list[tuple[type, str, object]] = []

    def __enter__(self) -> "StretchProbe":
        probe = self
        for cls, turn, breathe, name, pause in (
                (HistoryStore, "_work", "_breathe", "writer", HistoryStore.YIELD_S),
                (BusHistory, "_drain", "_breathe", "feed", BREATHE_S)):
            orig_turn, orig_breathe = getattr(cls, turn), getattr(cls, breathe)
            self._saved += [(cls, turn, orig_turn), (cls, breathe, orig_breathe)]

            def timed_turn(self_, _orig=orig_turn, _name=name):
                probe._mark.t = time.thread_time()
                try:
                    return _orig(self_)
                finally:
                    probe.stretches[_name].append(time.thread_time() - probe._mark.t)
                    del probe._mark.t   # (a breathe outside a turn starts no stretch)

            def timed_breathe(self_, _orig=orig_breathe, _name=name, _pause=pause):
                cpu, wall = time.thread_time(), time.perf_counter()
                _orig(self_)
                if time.perf_counter() - wall >= _pause / 2 and hasattr(probe._mark, "t"):
                    probe.stretches[_name].append(cpu - probe._mark.t)   # (it let go here)
                    probe._mark.t = time.thread_time()

            setattr(cls, turn, timed_turn)
            setattr(cls, breathe, timed_breathe)
        return self

    def __exit__(self, *_exc: object) -> None:
        for cls, name, orig in reversed(self._saved):
            setattr(cls, name, orig)

    def summary(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for name, xs in self.stretches.items():
            xs = sorted(xs)
            out[f"{name}_p99_ms"] = round(xs[int(len(xs) * 0.99)] * 1000, 3) if xs else 0.0
            out[f"{name}_max_ms"] = round(xs[-1] * 1000, 3) if xs else 0.0
        return out


def _churn(hub, stop: threading.Event, opened: list) -> None:
    n = 0
    while not stop.wait(CHURN_S):
        n += 1
        s = hub.open_session("api", f"churn{n}", "operator", f"10.0.0.9:{n}", True, None)
        opened.append(s)
        hub.close_session(s, "done")


def run(n: int, rate: int, size: int = 8, history: bool = True) -> dict:
    """One run: n frames at rate/s through a SocketCAN hub on vcan0, with or without the
    history. What it measured."""
    import resource   # (POSIX: this module also runs, and skips, on Windows)
    tmp = tempfile.mkdtemp(prefix="s2n_can_load_")
    folder = os.path.join(tmp, "c-load")
    pool = WriterPool()
    store = HistoryStore(folder, "c-load", limit=4096 << 20, kind="can", pool=pool) \
        if history else None
    line = Line("c-load")
    line.store = store
    cfg = CanBusConfig.from_dict({"name": "vcan0", "adapter": {"backend": "socketcan",
                                                               "channel": "vcan0"},
                                  "bus": {"fd": False, "listen_only": False},
                                  "tx": {"enabled": True},
                                  "record": {"ring_frames": 100000}})
    hub = CanHub(cfg, log=LOG)
    feed = attach(hub, line, LOG) if history else None
    sink = LatencySink()
    probe = StretchProbe()
    hub.start()
    try:
        deadline = time.monotonic() + 5
        while hub.state != "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert hub.state == "running", hub.snapshot()
        hub.open_session("native", "latency", "viewer", "", False, sink)
        probe.__enter__()
        periodic = hub.open_session("native", "periodic", "operator", "10.0.0.8:1", True, None)
        hub.periodic_add(periodic, TxRequest(0, 0x7F0, 0, 8, bytes(8), 0, 0),
                         PERIODIC_MS * 1_000_000)
        churned: list = []
        stop = threading.Event()
        churn = threading.Thread(target=_churn, args=(hub, stop, churned), daemon=True)
        cpu0 = resource.getrusage(resource.RUSAGE_SELF)
        t0 = time.monotonic()
        churn.start()
        try:
            sender = subprocess.run([sys.executable, "-c", SENDER, str(n), str(rate),
                                     str(size)], capture_output=True, text=True, timeout=600)
        finally:
            stop.set()
            churn.join(5)
        hub.close_session(periodic, "done")
        assert sender.returncode == 0, sender.stderr
        sent_s = float(sender.stdout.strip())
        # (the kernel tells the frames it dropped for a full socket buffer with the next frame
        # read: a last frame, number n, brings the count of drops at the end of the burst)
        _wait_seen(hub, n, 5)
        marker = socket.socket(29, socket.SOCK_RAW, 1)
        marker.bind(("vcan0",))
        marker.send(struct.pack("=IBBBB8s", 0x7FF, 4, 0, 0, 0, n.to_bytes(4, "little")))
        marker.close()
        _wait_seen(hub, n + 1, 30)
        if feed is not None:
            feed.sync(30)
            store.flush().result(60)
        wall = time.monotonic() - t0
        cpu1 = resource.getrusage(resource.RUSAGE_SELF)
        totals = hub.snapshot()["totals"]
    finally:
        probe.__exit__()
        hub.stop(10)
        if store is not None:
            store.close()
        pool.stop()
    cpu = (cpu1.ru_utime - cpu0.ru_utime) + (cpu1.ru_stime - cpu0.ru_stime)
    out = {"n": n, "rate": rate, "size": size, "history": history, "sent_s": sent_s,
           "fps": round(n / sent_s), "wall_s": round(wall, 3), "cpu_s": round(cpu, 3),
           "cpu_percent": round(100 * cpu / wall, 1), "dropped_below": totals["dropped"],
           "lat_p50_ms": round(_pct(sink.delays, 0.50), 3),
           "lat_p99_ms": round(_pct(sink.delays, 0.99), 3),
           "lat_max_ms": round(_pct(sink.delays, 1.0), 3), "delivered": len(sink.delays),
           **probe.summary()}
    if history:
        r = HistoryReader(folder)
        counters = []
        gap = 0
        tx_ok = 0
        own = periodic.history_sid
        for ev in r.iter_events(types=["can_rx", "can_tx", "gap"]):
            if ev.type == R.CAN_RX:
                if ev.can_id in (0x7FF,) or 0x100 <= ev.can_id <= 0x1FF:
                    counters.append(int.from_bytes(ev.data[:4], "little"))
            elif ev.type == R.CAN_TX:
                assert ev.sid == own and ev.can_id == 0x7F0, ev
                if ev.can_result == "ok":
                    tx_ok += 1
            else:
                gap += int(ev.attrs.get("frames", 0))
        table = r.session_table()
        names = {row.get("user") for row in table.values() if not row.get("open")}
        missing = [s.user for s in churned if s.user not in names]
        assert not missing, f"sessions not opened and closed in the history: {missing[:5]}"
        seen = totals["rx"] + totals["tx"] + totals["dropped"]
        assert len(counters) + tx_ok + gap == seen, (len(counters), tx_ok, gap, totals)
        raw = sum(b.raw_len for s in r.segments() for b in s.blocks)
        comp = sum(b.comp_len for s in r.segments() for b in s.blocks)
        disk = sum(os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder))
        unique = set(counters)
        assert len(unique) == len(counters), "a frame is in the history twice"
        assert unique <= set(range(n + 1))
        assert tx_ok > 0, "the periodic sender's echoes"
        if not gap:
            assert len(unique) == n + 1, (len(unique), n)
        out.update(recorded=len(unique), gap=gap, tx_ok=tx_ok, sessions=len(churned),
                   disk_bytes=disk,
                   disk_bps=round(disk / sent_s), raw_bytes=raw,
                   ratio=round(raw / comp, 2) if comp else None,
                   bytes_per_frame=round(disk / max(1, len(unique)), 1),
                   feed=feed.describe() if feed is not None else None)
    shutil.rmtree(tmp, ignore_errors=True)
    return out


def _show(label: str, r: dict) -> None:
    parts = [f"{r['n']} frames of {r['size']} B at {r['fps']}/s",
             f"CPU {r['cpu_percent']} %", f"latency p50 {r['lat_p50_ms']} ms",
             f"p99 {r['lat_p99_ms']} ms", f"max {r['lat_max_ms']} ms",
             f"dropped below the hub {r['dropped_below']}"]
    if r["history"]:
        parts += [f"recorded {r['recorded']} + {r['tx_ok']} CAN_TX", f"GAP {r['gap']}",
                  f"{r['sessions']} sessions churned",
                  f"disk {r['disk_bps'] / 1024:.1f} KiB/s ({r['bytes_per_frame']} B/frame)",
                  f"compression {r['ratio']}:1", f"recovered from the ring "
                  f"{r['feed']['recovered']}",
                  f"CPU stretches without a GIL yield: writer p99 {r['writer_p99_ms']} ms "
                  f"(max {r['writer_max_ms']}), feed p99 {r['feed_p99_ms']} ms "
                  f"(max {r['feed_max_ms']})"]
    print(f"  {label}: " + ", ".join(parts))


def tx_run(rate: int, seconds: float) -> dict:
    """The hub's own traffic: a session sends `rate` frames/s for `seconds` on vcan0 with
    the history on. What it measured."""
    tmp = tempfile.mkdtemp(prefix="s2n_can_load_tx_")
    folder = os.path.join(tmp, "c-load")
    pool = WriterPool()
    store = HistoryStore(folder, "c-load", limit=4096 << 20, kind="can", pool=pool)
    line = Line("c-load")
    line.store = store
    cfg = CanBusConfig.from_dict({"name": "vcan0", "adapter": {"backend": "socketcan",
                                                               "channel": "vcan0"},
                                  "bus": {"fd": False, "listen_only": False},
                                  "tx": {"enabled": True, "session_queue": 20000},
                                  "record": {"ring_frames": 100000}})
    hub = CanHub(cfg, log=LOG)
    feed = attach(hub, line, LOG)
    assert feed is not None
    probe = StretchProbe()
    hub.start()
    peak = 0
    n = int(rate * seconds)
    try:
        deadline = time.monotonic() + 5
        while hub.state != "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert hub.state == "running", hub.snapshot()
        with probe:
            s = hub.open_session("api", "sender", "operator", "10.0.0.7:1", True, None)
            t0 = time.monotonic()
            sent = 0
            while sent < n:   # (paced: what is due every 10 ms)
                due = min(n, int((time.monotonic() - t0) * rate) + 1)
                if due > sent:
                    codes = hub.submit(s, [TxRequest(0, 0x300 + ((sent + k) & 0xFF), 0, 8,
                                                     (sent + k).to_bytes(8, "little"), 0, 0)
                                           for k in range(due - sent)])
                    sent += sum(1 for c in codes if c == "queued")
                peak = max(peak, feed.describe()["queued"])
                time.sleep(0.01)
            took = time.monotonic() - t0
            end = time.monotonic() + 30
            while s.tx_ok + s.tx_expired + s.tx_failed < n and time.monotonic() < end:
                peak = max(peak, feed.describe()["queued"])
                time.sleep(0.01)
            session = {"ok": s.tx_ok, "expired": s.tx_expired, "failed": s.tx_failed}
            hub.close_session(s, "done")
            assert feed.sync(30)
            store.flush().result(60)
        state = feed.describe()
    finally:
        hub.stop(10)
        store.close()
        pool.stop()
    r = HistoryReader(folder)
    results = {"ok": 0, "expired": 0, "failed": 0}
    gap = 0
    for ev in r.iter_events(types=["can_tx", "gap"]):
        if ev.type == R.CAN_TX:
            results[ev.can_result] = results.get(ev.can_result, 0) + 1
        else:
            gap += int(ev.attrs.get("frames", 0))
    shutil.rmtree(tmp, ignore_errors=True)
    return {"rate": rate, "n": n, "fps": round(n / took), "results": results,
            "session": session, "gap": gap, "peak": peak, "recovered": state["recovered"],
            **probe.summary()}


def test_full_load_with_history():
    n, rate = (9000, 3000) if TRACED else (18000, 9000)
    without = run(n, rate, history=False)
    with_h = run(n, rate, history=True)
    _show("without the history", without)
    _show("with the history", with_h)
    print(f"load: {n} frames at {rate}/s (1 Mbit/s full load of 8-byte frames) and a "
          f"periodic sender on vcan0 with the history: no frame unaccounted (for "
          f"information: latency p99 {with_h['lat_p99_ms']} ms, without the history "
          f"{without['lat_p99_ms']} ms; CPU stretches p99 writer {with_h['writer_p99_ms']} "
          f"ms / feed {with_h['feed_p99_ms']} ms)  OK")
    for tx_rate, seconds in TX_CASES:
        rate_ = tx_rate // 3 if TRACED else tx_rate
        t = tx_run(rate_, seconds)
        print(f"  the hub's own traffic: {t['n']} frames at {t['fps']}/s: CAN_TX "
              f"{t['results']}, GAP {t['gap']}, recovered from the ring {t['recovered']}, feed "
              f"peak {t['peak']}, stretches writer p99 {t['writer_p99_ms']} ms / feed p99 "
              f"{t['feed_p99_ms']} ms (max {t['feed_max_ms']})")
        # (every frame queued has one CAN_TX record with the result its session counted; how
        # many expired in the queue, because the transmit path fell behind on a busy
        # machine, is the machine's)
        assert sum(t["results"].values()) == t["n"] and t["results"] == t["session"], t
        assert t["results"]["ok"] > 0 and t["gap"] == 0 and t["recovered"] == 0, t
        assert t["peak"] <= TX_PEAK, t
    print(f"load: the hub's own traffic at {', '.join(str(r) for r, _s in TX_CASES)} "
          "frames/s: every frame sent a CAN_TX record with its result, none from the "
          "ring, no GAP  OK")


def long_matrix():
    cases = [("1 Mbit/s full load, 8-byte frames, 30 s", 270000, 9000, 8),
             ("1 Mbit/s, 4-byte frames at the highest rate, 20 s", 250000, 12500, 4),
             ("as fast as vcan goes, 8-byte frames", 500000, 0, 8)]
    only = [int(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--case=")]
    for k, (label, n, rate, size) in enumerate(cases, 1):
        if only and k not in only:
            continue
        print(label)
        _show("without the history", run(n, rate, size, history=False))
        _show("with the history", run(n, rate, size, history=True))


def main():
    logging.basicConfig(level=logging.WARNING)
    have = sys.platform.startswith("linux") and os.path.exists("/sys/class/net/vcan0")
    if not have:
        why = "not Linux" if not sys.platform.startswith("linux") else "no vcan0"
        if OPT_IN:
            print(f"FAIL the CAN history load test was requested (SER2NETWEB_VCAN_TESTS=1) "
                  f"but {why}")
            return 1
        print(f"SKIP the CAN history load test: {why}; set SER2NETWEB_VCAN_TESTS=1 to fail "
              "instead")
        return 0
    if "--long" in sys.argv:
        long_matrix()
    else:
        test_full_load_with_history()
    print("\nPASS: CAN load with the traffic history")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
