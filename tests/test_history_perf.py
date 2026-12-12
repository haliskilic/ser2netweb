"""Performance with the traffic history on (issue #191, design review item 22): 24 bridges
carry traffic in both directions at once, byte-exact, first with the history off, then on
(every byte recorded, through one shared writer pool as HistoryManager runs them), and
the two runs are compared.

As tests/test_fullduplex.py: the device ends are os.openpty masters and the clients
blocking sockets, each serviced by its own thread, decoupled from the bridges' event loop.
Measured in each run: the wall time and aggregate throughput of PAYLOAD bytes both ways on
every bridge, and the round-trip latency of single bytes (client -> device -> client) on
one bridge while the others are busy. Checked: both runs byte-exact; with the history on
every byte is in the lines' histories (or counted in a GAP record); throughput at least
MIN_RATIO of the run without it and the 95th percentile latency within LATENCY_FACTOR of it
plus LATENCY_SLACK_S (bounds wide enough for a shared CI runner; the numbers are printed).

Linux (PTYs). Run: python3 tests/test_history_perf.py
SER2NET_PERF_FULL=1: 1 MB both ways per bridge and 1000 latency samples (the default, 128
KB and 200 samples, keeps the CI run short). Under coverage.py the bounds are not checked.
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from _server import free_port

if not hasattr(os, "openpty"):
    print("SKIP: no PTYs on this platform")
    sys.exit(0)

from ser2netweb.config import MappingConfig
from ser2netweb.engine.supervisor import Supervisor
from ser2netweb.history import records as R
from ser2netweb.history.capture import Recorder
from ser2netweb.history.manager import Line
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

FULL = os.environ.get("SER2NET_PERF_FULL") == "1"
N = 24
PAYLOAD = (1024 if FULL else 128) * 1024
SAMPLES = 1000 if FULL else 200
# under coverage.py (tests/coverage_run.py) the timings say nothing: only the bytes count
TRACED = bool(os.environ.get("COVERAGE_PROCESS_START"))
MIN_RATIO = 0.4
LATENCY_FACTOR = 3.0
LATENCY_SLACK_S = 0.02
MB = 1024 * 1024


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

    def __init__(self, folder: str, recorder: bool = True) -> None:
        self.folder = folder
        self.pool = WriterPool()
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

    def recorded(self) -> tuple[int, int, int]:
        """(bytes to the devices, bytes from them, bytes a GAP record says are missing)."""
        to = frm = gap = 0
        for line in self.lines.values():
            with HistoryReader(line.store.folder) as r:
                for e in r.iter_events():
                    if e.type == R.TO_DEVICE:
                        to += len(e.payload)
                    elif e.type == R.FROM_DEVICE:
                        frm += len(e.payload)
                    elif e.type == R.GAP:
                        gap += int(e.attrs.get("bytes", 0))
        return to, frm, gap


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
        for _ in range(200):
            if all((sup.status(m.id) or {}).get("state") == "running" for m in maps):
                break
            await asyncio.sleep(0.02)
        socks = [socket.create_connection(("127.0.0.1", p), timeout=20) for p in ports]
        for _ in range(500):
            if all((sup.status(m.id) or {}).get("client_count") == 1 for m in maps):
                break
            await asyncio.sleep(0.01)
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
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            await asyncio.sleep(0.02)
            if time.monotonic() - t0 > 120:
                raise AssertionError("traffic did not end within 120 s")
        elapsed = time.monotonic() - t0
        ok_cli = sum(cli_out[i] == [dev_pattern(i)] for i in range(N))
        ok_dev = sum(dev_out[i] == [cli_pattern(i)] for i in range(N))
        # latency on bridge 0 while the others carry traffic again
        for i in range(1, N):
            threading.Thread(target=fd_write, args=(masters[i], dev_pattern(i)), daemon=True).start()
            threading.Thread(target=socks[i].sendall, args=(cli_pattern(i),), daemon=True).start()
            threading.Thread(target=sock_recv, args=(socks[i], PAYLOAD, []), daemon=True).start()
            threading.Thread(target=fd_read, args=(masters[i], PAYLOAD, []), daemon=True).start()
        fut = asyncio.get_running_loop().run_in_executor(None, latency, socks[0], masters[0],
                                                         SAMPLES)
        rtts = await fut
        for s in socks:
            with suppress(OSError):
                s.close()
        await sup.stop_all()
        result = {"elapsed": elapsed, "mb_s": 2 * N * PAYLOAD / elapsed / 1e6,
                  "ok": ok_cli == N and ok_dev == N, "ok_cli": ok_cli, "ok_dev": ok_dev,
                  "p50_ms": statistics.median(rtts) * 1e3,
                  "p95_ms": sorted(rtts)[int(len(rtts) * 0.95) - 1] * 1e3}
        if lines is not None:
            lines.close()
            to, frm, gap = lines.recorded()
            result.update(recorded_to=to, recorded_from=frm, gap=gap)
        return result
    finally:
        await sup.stop_all()
        for m, s in ptys:
            for fd in (m, s):
                with suppress(OSError):
                    os.close(fd)
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print(f"=== {N} full-duplex bridges, {PAYLOAD // 1024} KB both ways each, "
          f"history off vs on ===")
    off = asyncio.run(scenario(False))
    on = asyncio.run(scenario(True))
    for name, r in (("off", off), ("on", on)):
        print(f"history {name:3}: {r['elapsed']:.2f} s, {r['mb_s']:.1f} MB/s, byte-exact "
              f"{r['ok_cli']}/{N} + {r['ok_dev']}/{N}, latency p50 {r['p50_ms']:.2f} ms "
              f"p95 {r['p95_ms']:.2f} ms")
    # (the latency phase sends more: at least the first phase's bytes are recorded)
    first = N * PAYLOAD
    print(f"recorded with history on: to the devices {on['recorded_to']} B, from them "
          f"{on['recorded_from']} B, in gaps {on['gap']} B (the first phase alone: "
          f"{first} B each way)")
    assert off["ok"] and on["ok"], (off, on)
    assert on["recorded_to"] + on["gap"] >= first and \
        on["recorded_from"] + on["gap"] >= first, on
    ratio = on["mb_s"] / off["mb_s"]
    print(f"throughput with history: {ratio * 100:.0f}% of without (bound {MIN_RATIO * 100:.0f}%)")
    assert TRACED or ratio >= MIN_RATIO, (off, on)
    bound = off["p95_ms"] * LATENCY_FACTOR + LATENCY_SLACK_S * 1e3
    print(f"latency p95 with history: {on['p95_ms']:.2f} ms (bound {bound:.2f} ms)")
    assert TRACED or on["p95_ms"] <= bound, (off, on)
    if TRACED:
        print("(under coverage: the bounds are not checked, only the bytes)")
    print("\nPASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
