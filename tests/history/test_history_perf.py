"""Performance with the traffic history on (issue #191, design review item 22): 24 bridges
carry traffic in both directions at once, byte-exact, with the history off and on (every
byte recorded, through capture.Recorder and one shared writer pool, as AppState runs
them). A warm-up pair of runs is left out; then the runs alternate in pairs (off, on, on,
off, ...) and their medians are compared.

As tests/serial/test_fullduplex.py: the device ends are os.openpty masters and the clients
blocking sockets, each serviced by its own thread, decoupled from the bridges' event loop.
Each run: PAYLOAD bytes both ways on every bridge at once (wall time, aggregate
throughput), then SAMPLES round trips of one byte (client -> device -> client) on one
bridge while the others are quiet (latency: what recording a round trip costs; it starts
once the writers have caught up with the burst, and how long that took is printed).

Checked (the test fails on these only):
  * every run byte-exact both ways;
  * with the history on, each line's history holds exactly what its bridge carried, in
    order, both directions and both phases, every byte to the device in its client's
    session (never session 0), and no GAP record (WRITER_BUDGET: in the full run a third of
    its traffic, so writers that fall behind lose bytes and fail the test);
  * the capture side hands each line's traffic over in batches: at most bytes /
    BATCH_BYTES + seconds / TICK_S + HANDOVER_SLACK hand-overs per line (an operation
    count, not a time: a capture point that handed over per chunk fails);
  * the event loop's thread CPU time with the history at most LOOP_CPU_FACTOR times
    without plus LOOP_CPU_SLACK_S, per pair of runs (a loose bound, not under coverage).
Printed, not checked (a shared runner's neighbours move wall-clock times far more than
the history does): throughput, round-trip latency (median, 95th percentile), and the CPU
time of the process and of the event loop's thread during the burst, against the lane's
targets (>= 90 % of the throughput, <= +0.1 ms median latency).

Linux (PTYs). Run: python3 tests/history/test_history_perf.py
SER2NET_PERF_FULL=1: 1 MB both ways per bridge, 1000 latency samples, 3 pairs (the
default, 128 KB, 300 samples, 1 pair, keeps the CI run short).
"""
import asyncio
import os
import select
import shutil
import socket
import statistics
import sys
import tempfile
import threading
import time
from contextlib import suppress
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import free_port

if not hasattr(os, "openpty"):
    print("SKIP: no PTYs on this platform")
    sys.exit(0)

from ser2netweb.config import MappingConfig
from ser2netweb.engine.supervisor import Supervisor
from ser2netweb.history import capture
from ser2netweb.history import records as R
from ser2netweb.history.capture import Recorder
from ser2netweb.history.manager import Line
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

FULL = os.environ.get("SER2NET_PERF_FULL") == "1"
N = 24
PAYLOAD = (1024 if FULL else 128) * 1024
SAMPLES = 1000 if FULL else 300
PAIRS = 3 if FULL else 1      # (off, on, on, off) each, after a warm-up pair left out
MB = 1024 * 1024
# the writers' memory budget. The pool starts with one writer and adds one at most every
# pool.GROW_EVERY_S while it falls behind: the default run's burst (2 x N x PAYLOAD = 6 MB
# in well under a second) is shorter than that, so its budget holds the burst; the full
# run's (48 MB) is longer and its budget a third of it, so the writers must keep up
# (always above N x Recorder.BATCH_BYTES, what the lines may hand over at once)
WRITER_BUDGET = (16 if FULL else 8) * MB
TARGET_RATIO, TARGET_MEDIAN_S = 0.9, 0.0001   # the lane's targets (printed)
HANDOVER_SLACK = 20                 # hand-overs a line makes for its control records
LOOP_CPU_FACTOR, LOOP_CPU_SLACK_S = 1.5, 0.3
TRACED = bool(os.environ.get("COVERAGE_PROCESS_START"))   # (coverage.py: no CPU bound)


def cli_pattern(i):
    return bytes((i + j) % 256 for j in range(PAYLOAD))


def dev_pattern(i):
    return bytes((i + j + 117) % 256 for j in range(PAYLOAD))


def fd_write(fd, data):
    off = 0
    while off < len(data):
        try:
            off += os.write(fd, data[off:off + 65536])
        except BlockingIOError:
            time.sleep(0.001)
        except OSError:
            break


def fd_read(fd, n, out):
    buf = bytearray()
    while len(buf) < n:
        try:
            d = os.read(fd, n - len(buf))
        except BlockingIOError:
            time.sleep(0.001)
            continue
        except OSError:
            break
        if not d:
            break
        buf += d
    out.append(bytes(buf))


def sock_recv(sock, n, out):
    buf = bytearray()
    while len(buf) < n:
        try:
            d = sock.recv(n - len(buf))
        except OSError:
            break
        if not d:
            break
        buf += d
    out.append(bytes(buf))


def raw_pty():
    import tty
    master, slave = os.openpty()
    tty.setraw(slave)
    return master, slave


class Lines:
    """The supervisor's history as capture.MappingLines gives it (a Recorder per mapping in
    front of its line; recorder=False: the bare line) over stores of one pool."""

    def __init__(self, folder: str, recorder: bool = True,
                 budget: int = WRITER_BUDGET) -> None:
        self.folder = folder
        self.pool = WriterPool(budget=budget)
        self.recorder = recorder
        self.lines: dict[str, Line] = {}
        self.recorders: dict[str, Recorder] = {}

    def line(self, mapping_id: str):
        line = self.lines.get(mapping_id)
        if line is None:
            line = self.lines[mapping_id] = Line(f"m-{mapping_id}")
            line.store = HistoryStore(os.path.join(self.folder, f"m-{mapping_id}"),
                                      f"m-{mapping_id}", limit=200 * MB, pool=self.pool)
            self.recorders[mapping_id] = Recorder(line)
        return self.recorders[mapping_id] if self.recorder else line

    async def ready(self, mapping_id: str) -> None:
        self.line(mapping_id)

    def close(self) -> None:
        for line in self.lines.values():
            line.store.close()
        self.pool.stop()

    def sid0(self, mapping_id: str) -> int:
        """Records to the device in session 0 (the client's bytes must be in its own)."""
        with HistoryReader(self.lines[mapping_id].store.folder) as r:
            return sum(1 for e in r.iter_events() if e.type == R.TO_DEVICE and not e.sid)

    def recorded(self, mapping_id: str) -> tuple[bytes, bytes, int]:
        """(the bytes to the device, the bytes from it, bytes a GAP record says are
        missing) of one line, in order."""
        to, frm, gap = bytearray(), bytearray(), 0
        with HistoryReader(self.lines[mapping_id].store.folder) as r:
            for e in r.iter_events():
                if e.type == R.TO_DEVICE:
                    to += e.payload
                elif e.type == R.FROM_DEVICE:
                    frm += e.payload
                elif e.type == R.GAP:
                    gap += int(e.attrs.get("bytes", 0)) + int(e.attrs.get("records", 0))
        return bytes(to), bytes(frm), gap


def latency(sock, master, samples: int) -> list[float]:
    """Round trips of one byte: client -> device, then device -> client."""
    out = []
    for _ in range(samples):
        t0 = time.perf_counter()
        sock.sendall(b"p")
        if not select.select([master], [], [], 10)[0] or os.read(master, 1) != b"p":
            raise AssertionError("the byte did not reach the device")
        os.write(master, b"q")
        if sock.recv(1) != b"q":
            raise AssertionError("echo lost")
        out.append(time.perf_counter() - t0)
    return out


async def scenario(history: bool) -> dict:
    tmp = tempfile.mkdtemp(prefix="s2n_hist_perf_")
    lines = Lines(tmp) if history else None
    began = time.monotonic()
    handovers: dict[int, int] = {}
    real_hand_over = capture.hand_over

    def counting(store, records):
        handovers[id(store)] = handovers.get(id(store), 0) + 1
        return real_hand_over(store, records)
    patch = mock.patch.object(capture, "hand_over", counting)
    patch.start()
    ptys = [raw_pty() for _ in range(N)]
    masters = [m for m, _s in ptys]
    ports = [free_port() for _ in range(N)]
    sup = Supervisor(logger=lambda _m: None, history=lines)
    maps = [MappingConfig.from_dict({
        "name": f"perf{i}", "enabled": True,
        "serial": {"port": os.ttyname(s), "baudrate": 115200},
        "network": {"protocol": "raw", "bind_ip": "127.0.0.1", "port": ports[i]}})
        for i, (_m, s) in enumerate(ptys)]
    try:
        await asyncio.gather(*(sup.apply_mapping(m) for m in maps))
        # every serial port open ("running" is said before the port is: what a client sends
        # meanwhile is dropped, and the device's reader would wait for it for good)
        for _ in range(1500):
            if all(getattr(sup.get_runner(m.id), "_link", None) is not None
                   and sup.get_runner(m.id)._link.is_open for m in maps):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the serial ports did not open within 30 s")
        socks = [socket.create_connection(("127.0.0.1", p), timeout=20) for p in ports]
        for _ in range(3000):   # (the device's output before a client is there is dropped)
            if all((sup.status(m.id) or {}).get("client_count") == 1 for m in maps):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("the clients were not all taken within 30 s")
        cli_out = [[] for _ in range(N)]
        dev_out = [[] for _ in range(N)]
        threads = []
        for i in range(N):
            threads += [threading.Thread(target=fd_write, args=(masters[i], dev_pattern(i))),
                        threading.Thread(target=fd_read, args=(masters[i], PAYLOAD, dev_out[i])),
                        threading.Thread(target=socks[i].sendall, args=(cli_pattern(i),)),
                        threading.Thread(target=sock_recv, args=(socks[i], PAYLOAD, cli_out[i]))]
        for t in threads:
            t.daemon = True
        t0 = time.monotonic()
        cpu0, loop0 = time.process_time(), time.thread_time()
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            await asyncio.sleep(0.02)
            if time.monotonic() - t0 > 120:
                raise AssertionError("traffic did not end within 120 s")
        elapsed = time.monotonic() - t0
        ok_cli = sum(cli_out[i] == [dev_pattern(i)] for i in range(N))
        ok_dev = sum(dev_out[i] == [cli_pattern(i)] for i in range(N))
        drained = 0.0
        if lines is not None:  # (the writers catch up with the burst first: timed, printed)
            t1 = time.monotonic()
            for rec in lines.recorders.values():
                rec.flush()
            await asyncio.gather(*(asyncio.wrap_future(ln.store.flush())
                                   for ln in lines.lines.values()))
            drained = time.monotonic() - t1
        cpu, loop_cpu = time.process_time() - cpu0, time.thread_time() - loop0
        # latency on bridge 0, the others quiet
        rtts = await asyncio.get_running_loop().run_in_executor(
            None, latency, socks[0], masters[0], SAMPLES)
        for s in socks:
            with suppress(OSError):
                s.close()
        await sup.stop_all()
        result = {"elapsed": elapsed, "mb_s": 2 * N * PAYLOAD / elapsed / 1e6, "drained": drained,
                  "cpu": cpu, "loop_cpu": loop_cpu,
                  "ok": ok_cli == N and ok_dev == N, "ok_cli": ok_cli, "ok_dev": ok_dev,
                  "p50": statistics.median(rtts),
                  "p95": sorted(rtts)[int(len(rtts) * 0.95) - 1]}
        if lines is not None:
            lines.close()
            seconds = time.monotonic() - began
            exact, gap, sid0, most = 0, 0, 0, 0
            for i, m in enumerate(maps):
                to, frm, lost = lines.recorded(m.id)
                gap += lost
                sid0 += lines.sid0(m.id)
                want_to = cli_pattern(i) + (b"p" * SAMPLES if i == 0 else b"")
                want_from = dev_pattern(i) + (b"q" * SAMPLES if i == 0 else b"")
                exact += to == want_to and frm == want_from
                made = handovers.get(id(lines.lines[m.id].store), 0)
                bound = (len(want_to) + len(want_from)) // Recorder.BATCH_BYTES + \
                    int(seconds / Recorder.TICK_S) + 1 + HANDOVER_SLACK
                assert made <= bound, (m.name, made, bound)
                most = max(most, made)
            result.update(exact=exact, gap=gap, sid0=sid0, handovers=most)
        return result
    finally:
        patch.stop()
        await sup.stop_all()
        for m, s in ptys:
            for fd in (m, s):
                with suppress(OSError):
                    os.close(fd)
        shutil.rmtree(tmp, ignore_errors=True)


def run(name: str) -> dict:
    r = asyncio.run(scenario(name == "on"))
    print(f"history {name:3}: {r['elapsed']:.2f} s, {r['mb_s']:.1f} MB/s, cpu {r['cpu']:.2f} s "
          f"(loop {r['loop_cpu']:.2f} s), byte-exact {r['ok_cli']}/{N} + {r['ok_dev']}/{N}, "
          f"latency p50 {r['p50'] * 1e3:.3f} ms p95 {r['p95'] * 1e3:.3f} ms"
          + (f", writers caught up in {r['drained']:.2f} s, lines exact {r['exact']}/{N}, "
             f"gap {r['gap']}, hand-overs <= {r['handovers']} a line" if name == "on" else ""))
    assert r["ok"], r
    if name == "on":
        assert r["exact"] == N and r["gap"] == 0 and r["sid0"] == 0, r
    return r


def main() -> int:
    print(f"=== {N} full-duplex bridges, {PAYLOAD // 1024} KB both ways each, history off vs "
          f"on: a warm-up pair, then {PAIRS} x (off, on, on, off) ===")
    for name in ("off", "on"):   # (warm-up: imports, caches, the first PTYs; left out)
        run(name)
    runs: dict[str, list[dict]] = {"off": [], "on": []}
    for _ in range(PAIRS):
        pair: dict[str, list[dict]] = {"off": [], "on": []}
        for name in ("off", "on", "on", "off"):
            r = run(name)
            runs[name].append(r)
            pair[name].append(r)
        loop_off = statistics.mean(r["loop_cpu"] for r in pair["off"])
        loop_on = statistics.mean(r["loop_cpu"] for r in pair["on"])
        print(f"event loop thread CPU: off {loop_off:.2f} s, on {loop_on:.2f} s (bound "
              f"{LOOP_CPU_FACTOR} x off + {LOOP_CPU_SLACK_S} s"
              + (", not checked under coverage)" if TRACED else ")"))
        if not TRACED:
            assert loop_on <= LOOP_CPU_FACTOR * loop_off + LOOP_CPU_SLACK_S, (loop_on, loop_off)
    med = {name: {k: statistics.median(r[k] for r in rs)
                  for k in ("mb_s", "p50", "p95", "cpu", "loop_cpu")}
           for name, rs in runs.items()}
    off, on = med["off"], med["on"]
    ratio = on["mb_s"] / off["mb_s"]
    extra = on["p50"] - off["p50"]
    print(f"median (printed, not checked): throughput {off['mb_s']:.1f} -> {on['mb_s']:.1f} MB/s "
          f"({ratio * 100:.0f} %; target >= {TARGET_RATIO * 100:.0f} %), latency p50 "
          f"{off['p50'] * 1e3:.3f} -> {on['p50'] * 1e3:.3f} ms ({extra * 1e3:+.3f} ms; target "
          f"<= +{TARGET_MEDIAN_S * 1e3:.1f}), p95 {off['p95'] * 1e3:.3f} -> "
          f"{on['p95'] * 1e3:.3f} ms, cpu {off['cpu']:.2f} -> {on['cpu']:.2f} s, loop thread "
          f"{off['loop_cpu']:.2f} -> {on['loop_cpu']:.2f} s")
    print("\nPASS")
    return 0

if __name__ == "__main__":
    sys.exit(main())
