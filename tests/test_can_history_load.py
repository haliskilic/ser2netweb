"""CAN load with the traffic history on (the performance regression check of 3.6.0): a
SocketCAN hub on vcan0 records every frame a sender process puts on vcan0 at a high rate.

Checked: every frame the sender sent is in the history (its counter in the data), or a GAP
record counts it (recorded + lost == sent, no frame twice; a last marker frame brings the
kernel's count of frames it dropped at the end of a burst, which SocketCAN reports only with
the next frame read); the hub's delivery latency
(kernel time stamp to a session's sink, in the hub's reader thread) with the history on
stays within a sane bound of the same run without it. Printed: frames/s, history bytes/s on
disk, CPU of this process (hub, feed and writer threads), the compression ratio, the
latency percentiles.

A classic frame of 8 bytes takes about 111 bits on the wire (no stuffing; up to 135 with
the worst stuffing): 1 Mbit/s full load is about 9000 such frames per second. vcan has no
bit rate, so the sender's pace is the load. The default run is short (CI); with --long it
runs the matrix of the report (1 Mbit/s full load of 8-byte frames for 30 s, short frames
at the highest frame rate of 1 Mbit/s, and as fast as vcan and the sender go).

Linux with vcan0 only (tools/in_netns.sh creates it): prints a SKIP line otherwise (set
SER2NETWEB_VCAN_TESTS=1 to fail instead). Run: python3 tests/test_can_history_load.py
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
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ser2netweb import envvars
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.history import attach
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


def _wait_seen(hub, count: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        totals = hub.snapshot()["totals"]
        if totals["rx"] + totals["tx"] + totals["dropped"] >= count:
            return
        time.sleep(0.05)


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
                                  "record": {"ring_frames": 100000}})
    hub = CanHub(cfg, log=LOG)
    feed = attach(hub, line, LOG) if history else None
    sink = LatencySink()
    hub.start()
    try:
        deadline = time.monotonic() + 5
        while hub.state != "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert hub.state == "running", hub.snapshot()
        hub.open_session("native", "latency", "viewer", "", False, sink)
        cpu0 = resource.getrusage(resource.RUSAGE_SELF)
        t0 = time.monotonic()
        sender = subprocess.run([sys.executable, "-c", SENDER, str(n), str(rate), str(size)],
                                capture_output=True, text=True, timeout=600)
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
           "lat_max_ms": round(_pct(sink.delays, 1.0), 3), "delivered": len(sink.delays)}
    if history:
        r = HistoryReader(folder)
        counters = []
        gap = 0
        for ev in r.iter_events(types=["can_rx", "gap"]):
            if ev.type == R.CAN_RX:
                counters.append(int.from_bytes(ev.data[:4], "little"))
            else:
                gap += int(ev.attrs.get("frames", 0))
        raw = sum(b.raw_len for s in r.segments() for b in s.blocks)
        comp = sum(b.comp_len for s in r.segments() for b in s.blocks)
        disk = sum(os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder))
        unique = set(counters)
        assert len(unique) == len(counters), "a frame is in the history twice"
        assert len(unique) + gap == n + 1, (len(unique), gap, n, totals)
        assert unique <= set(range(n + 1))
        out.update(recorded=len(unique), gap=gap, disk_bytes=disk,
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
        parts += [f"recorded {r['recorded']}", f"GAP {r['gap']}",
                  f"disk {r['disk_bps'] / 1024:.1f} KiB/s ({r['bytes_per_frame']} B/frame)",
                  f"compression {r['ratio']}:1", f"recovered from the ring "
                  f"{r['feed']['recovered']}"]
    print(f"  {label}: " + ", ".join(parts))


def test_full_load_with_history():
    n, rate = (9000, 3000) if TRACED else (27000, 9000)
    without = run(n, rate, history=False)
    with_h = run(n, rate, history=True)
    _show("without the history", without)
    _show("with the history", with_h)
    assert with_h["recorded"] + with_h["gap"] == n + 1
    # (the hub's reader only queues for the history: a sane bound, generous for CI runners)
    bound = 3 * without["lat_p99_ms"] + 20
    assert with_h["lat_p99_ms"] <= bound, (with_h["lat_p99_ms"], bound)
    print(f"load: {n} frames at {rate}/s (1 Mbit/s full load of 8-byte frames) on vcan0 with "
          f"the history: every frame recorded or counted in a GAP, the delivery latency "
          f"p99 {with_h['lat_p99_ms']} ms (without: {without['lat_p99_ms']} ms)  OK")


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
        why = "not Linux" if not sys.platform.startswith("linux") else \
            "no vcan0 (tools/in_netns.sh creates it)"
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
