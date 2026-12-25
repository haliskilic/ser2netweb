"""The traffic history's shared CPU budget (#226, ser2netweb/history/budget.py).

Checked:
  * the places: one holder at a time (SLOTS 1), a nested place is free, a waiter whose
    cancel flag is set gives up without a place, tick() does nothing in a thread that holds
    none, a waiting kind is served before a kind that used more (no kind starved by many
    calls of another, short calls not stuck behind long turns), a kind that comes back
    after a pause starts level (no credit saved up);
  * the event loop goes first: work that finds the loop's beat late sleeps until it beats
    (at most YIELD_S: a loop that never beats again doesn't stop the work, and nothing
    spins while it waits);
  * a scripted combined load in this process: bridges on the event loop (echo pairs that
    send and receive all the time), and at once downloads (text, JSON Lines), searches,
    archive files, relayed downloads and replay reads of real histories, each through the
    budget as the server runs them. The event loop's lag (a request answered on the loop,
    as /healthz) has a median under LAG_MAX and a maximum under 10 x LAG_MAX (generous:
    S2N_BUDGET_LAG_MAX, default 0.1 s; measured 0.37 s / 0.75 s without the budget on the
    server; a run prints both here, without and with), and every kind gets work done.

Run: python3 tests/history/test_history_budget.py
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import os
import random
import shutil
import statistics
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.history import budget as B
from ser2netweb.history import export as hx
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

LAG_MAX = float(os.environ.get("S2N_BUDGET_LAG_MAX", "0.1"))
LOAD_S = float(os.environ.get("S2N_BUDGET_LOAD_S", "6"))
BRIDGES = int(os.environ.get("S2N_BUDGET_BRIDGES", "16"))


def test_places():
    b = B.Budget(slots=1)
    inside, most = [0], [0]
    lock = threading.Lock()

    def work():
        with b.slot("export"):
            with lock:
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            with b.slot("search"):   # (nested: no second place, no deadlock)
                time.sleep(0.005)
            with lock:
                inside[0] -= 1
    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert most[0] == 1, most
    assert b.stats()["export"]["turns"] == 8 and "search" not in b.stats(), b.stats()
    # a waiter whose cancel flag is set gives up (and the place is not lost);
    # an already-cancelled caller returns False immediately without blocking
    pre = threading.Event()
    pre.set()
    t0 = time.monotonic()
    assert b._acquire("search", pre) is False and time.monotonic() - t0 < 0.05
    cancel = threading.Event()
    got = []
    with b.slot("archive"):
        t = threading.Thread(target=lambda: got.append(b._acquire("search", cancel)))
        t.start()
        deadline = time.monotonic() + 2.0
        while b.waiting() < 1 and time.monotonic() < deadline:
            time.sleep(0.002)
        assert b.waiting() == 1
        cancel.set()
        t.join(2)
        assert got == [False] and b.waiting() == 0, (got, b.waiting())
    assert b._free == 1, b._free
    # tick() without a place: nothing
    t0 = time.monotonic()
    for _ in range(10000):
        b.tick()
    assert time.monotonic() - t0 < 1.0
    print("places: one holder, nested free, a cancelled waiter gives up, tick() without "
          "a place does nothing  OK")


def test_still_holder():
    """A holder that waits for something else (no tick() for STALL_S) holds nobody up for
    longer: the waiters get places of their own; the places come back after."""
    b = B.Budget(slots=1)
    release = threading.Event()
    waited = []

    entered = threading.Event()

    def blocked():
        with b.slot("replay"):
            entered.set()
            release.wait(10)   # (a build held up, a disk that hangs)

    def waiter(kind):
        t0 = time.monotonic()
        with b.slot(kind):
            waited.append(time.monotonic() - t0)
    first = threading.Thread(target=blocked)
    first.start()
    assert entered.wait(2)
    others = [threading.Thread(target=waiter, args=(k,)) for k in ("replay", "export", "search")]
    for t in others:
        t.start()
    for t in others:
        t.join(5)
    assert len(waited) == 3 and all(B.STALL_S * 0.8 < w < B.STALL_S * 4 for w in waited), waited
    assert b.lent == 1, b.lent
    # while `first` remains stalled, active work runs at full speed across quanta (no 500 ms
    # wait per turn, no extra lending)
    t_run = time.monotonic()
    turns = 0
    with b.slot("export"):
        end = t_run + 0.08
        while time.monotonic() < end:
            sum(range(1000))
            b.tick()
            turns += 1
    assert time.monotonic() - t_run < 0.35 and b.lent == 1 and turns >= 5, (b.lent, turns)
    # a stalled holder is not counted in _holding, so it cannot anchor min(active) at 0
    # and starve an already-active kind when a third kind arrives
    stop_r = threading.Event()
    got_r = {"search": 0, "export": 0}
    lock_r = threading.Lock()

    def spin_r(kind):
        while not stop_r.is_set():
            with b.slot(kind):
                sum(range(2000))
                b.tick()
                with lock_r:
                    got_r[kind] += 1

    ts_s = [threading.Thread(target=spin_r, args=("search",)) for _ in range(2)]
    for t in ts_s:
        t.start()
    time.sleep(0.2)
    before_s = got_r["search"]
    ts_e = [threading.Thread(target=spin_r, args=("export",)) for _ in range(2)]
    for t in ts_e:
        t.start()
    time.sleep(0.25)
    stop_r.set()
    for t in ts_s + ts_e:
        t.join(5)
    assert got_r["search"] - before_s >= 3 and got_r["export"] >= 3, (before_s, got_r)
    release.set()
    first.join(5)
    assert b._free == 1 and not b._holders and b.waiting() == 0, (b._free, b._holders)
    # suspend() hands the place to another thread at once and takes it back cleanly
    b_sup = B.Budget(slots=1)
    gate = threading.Event()
    ran_during = threading.Event()
    took_back = []

    def susp():
        with b_sup.slot("export"):
            with b_sup.suspend():
                gate.set()
                ran_during.wait(2)
            took_back.append(b_sup._free)

    t_sup = threading.Thread(target=susp)
    t_sup.start()
    assert gate.wait(2)
    t_got = time.monotonic()
    with b_sup.slot("search"):   # (well before a still holder's place would be lent)
        t_got = time.monotonic() - t_got
        ran_during.set()
        time.sleep(0.05)
        assert not took_back, "two hold the one place"
    t_sup.join(2)
    assert t_got < B.STALL_S * 0.8 and b_sup.lent == 0, (t_got, b_sup.lent)
    assert took_back == [0], (took_back, "suspend() did not take the place back")
    assert b_sup._free == 1 and not b_sup._holders and b_sup.waiting() == 0
    # a holder that ticks is not still: the waiter waits for its turn
    b2 = B.Budget(slots=1, quantum_s=10.0)
    stop = threading.Event()
    busy_in = threading.Event()

    def busy():
        with b2.slot("export"):
            busy_in.set()
            while not stop.is_set():
                b2.tick()
                time.sleep(0.01)
    t = threading.Thread(target=busy)
    t.start()
    assert busy_in.wait(2)
    got = []
    w = threading.Thread(target=lambda: got.append(b2._acquire("search")))
    w.start()
    w.join(B.STALL_S * 3)
    assert not got and b2.lent == 0, (got, b2.lent)
    stop.set()
    t.join(5)
    w.join(5)
    assert got == [True], got
    print(f"a still holder: the waiters went on after {max(waited) * 1000:.0f} ms with places "
          "of their own; a holder that ticks keeps its turn  OK")


def test_fair_kinds():
    """Many long calls of one kind and short calls of another: the short ones get their
    place after at most about one turn, and both kinds get done."""
    b = B.Budget(slots=1, quantum_s=0.02, pause_s=0.001)
    stop = threading.Event()
    done = {"replay": 0, "export": 0}

    def long_work():
        while not stop.is_set():
            with b.slot("replay"):
                t_end = time.monotonic() + 0.2
                while time.monotonic() < t_end:   # (a long read: ticks between blocks)
                    sum(range(2000))
                    b.tick()
            done["replay"] += 1

    def short_work():
        while not stop.is_set():
            with b.slot("export"):
                sum(range(2000))
            done["export"] += 1
            time.sleep(0.002)   # (the piece goes to the client)
    threads = [threading.Thread(target=long_work) for _ in range(4)] + \
        [threading.Thread(target=short_work)]
    for t in threads:
        t.start()
    time.sleep(2.0)
    stop.set()
    for t in threads:
        t.join(10)
    st = b.stats()
    print(f"  turns {st['replay']['turns']} replay / {st['export']['turns']} export, "
          f"longest wait {st['export']['max_wait_s'] * 1000:.0f} ms (export), "
          f"{st['replay']['max_wait_s'] * 1000:.0f} ms (replay); done {done}")
    assert done["replay"] >= 1 and done["export"] >= 40, done
    assert st["export"]["max_wait_s"] < 0.5, st
    # a kind that comes back after a pause starts level, with no credit saved up
    b._used = {"replay": 100.0}
    b._holding = {"replay": 1}
    b._level("export")
    assert b._used["export"] == 100.0, b._used
    print("kinds: the short calls are served between the long turns, no kind starved, no "
          "credit saved up  OK")


def test_per_call_and_urgent():
    """Shares per call: three calls of one kind get about three times the time of one call
    of another (which is not starved). Urgent work (an archive file for a destination
    about to lose records) gets the place at the holder's next tick() and keeps it past
    its turn while no other urgent work waits."""
    b = B.Budget(slots=1, quantum_s=0.01, pause_s=0.001)
    stop = threading.Event()
    held = {"export": 0.0, "replay": 0.0}
    lock = threading.Lock()

    def spin(kind):
        while not stop.is_set():
            with b.slot(kind):
                for _ in range(20):
                    t0 = time.perf_counter()   # (the work's own time, not a wait in tick())
                    sum(range(3000))
                    with lock:
                        held[kind] += time.perf_counter() - t0
                    b.tick()
    threads = [threading.Thread(target=spin, args=("export",)) for _ in range(3)] + \
        [threading.Thread(target=spin, args=("replay",))]
    for t in threads:
        t.start()
    time.sleep(2.0)
    # urgent work comes: it is served at once and keeps the place
    got = []

    def urgent():
        t0 = time.monotonic()
        with b.slot("archive", urgent=True):
            got.append(time.monotonic() - t0)
            before = dict(held)
            end = time.monotonic() + 0.3
            while time.monotonic() < end:
                sum(range(3000))
                b.tick()
            got.append({k: held[k] - before[k] for k in held})
    u = threading.Thread(target=urgent)
    u.start()
    u.join(5)
    stop.set()
    for t in threads:
        t.join(10)
    ratio = held["export"] / max(held["replay"], 1e-9)
    print(f"  per call: export (3 calls) {held['export']:.2f} s, replay (1 call) "
          f"{held['replay']:.2f} s, ratio {ratio:.1f}; urgent served after "
          f"{got[0] * 1000:.0f} ms, the others meanwhile {got[1]}")
    assert 2.0 < ratio < 4.5, held
    assert held["replay"] > 0.1, "not starved"
    assert got[0] < 0.2, got
    assert all(v < 0.05 for v in got[1].values()), got   # (nobody else while it held)
    # a call waiting inside tick() leaves promptly when cancelled, without double-release
    b2 = B.Budget(slots=1, quantum_s=0.005, pause_s=0.001)
    cancel = threading.Event()
    urgent_hold = threading.Event()
    urgent_entered = threading.Event()
    non_urgent_entered = threading.Event()
    left_at: list[float] = []

    def long_urgent():
        with b2.slot("archive", urgent=lambda: True):
            urgent_entered.set()
            urgent_hold.wait(5)

    def cancellable():
        with b2.slot("export", cancel):
            non_urgent_entered.set()
            while not b2.waiting():
                time.sleep(0.005)
            b2.tick()   # (yields to waiting urgent call, then waits with cancel)
            left_at.append(time.monotonic())

    t_nu = threading.Thread(target=cancellable)
    t_nu.start()
    assert non_urgent_entered.wait(2)
    t_u = threading.Thread(target=long_urgent)
    t_u.start()
    assert urgent_entered.wait(2)
    t_cancel = time.monotonic()
    cancel.set()
    t_nu.join(2)
    assert not t_nu.is_alive() and left_at and left_at[0] - t_cancel < 1.0, left_at
    urgent_hold.set()
    t_u.join(2)
    assert b2._free == 1 and not b2._holders and b2.waiting() == 0, (b2._free, b2._holders)
    # solo run going idle clears historical debt (no starvation when returning later)
    b3 = B.Budget(slots=1, quantum_s=0.01, pause_s=0.001)
    b3._used["export"] = 60.0   # (simulates 60 s solo export before going idle)
    stop3 = threading.Event()
    got3 = {"export": 0, "replay": 0}
    lock3 = threading.Lock()

    def spin3(kind):
        while not stop3.is_set():
            with b3.slot(kind):
                sum(range(2000))
                b3.tick()
                with lock3:
                    got3[kind] += 1

    ts3 = [threading.Thread(target=spin3, args=("replay",)) for _ in range(2)]
    for t in ts3:
        t.start()
    time.sleep(0.05)
    te3 = threading.Thread(target=spin3, args=("export",))
    te3.start()
    time.sleep(0.4)
    stop3.set()
    for t in ts3 + [te3]:
        t.join(5)
    assert got3["export"] >= 5 and got3["replay"] >= 5, got3
    # urgent work does not build debt that starves non-urgent work of the same kind afterwards
    b4 = B.Budget(slots=1, quantum_s=0.01, pause_s=0.001)
    with b4.slot("archive", urgent=True):
        end = time.monotonic() + 0.25
        while time.monotonic() < end:
            sum(range(2000))
            b4.tick()
    stop4 = threading.Event()
    got4 = {"archive": 0, "export": 0}
    lock4 = threading.Lock()

    def spin4(kind):
        while not stop4.is_set():
            with b4.slot(kind):
                sum(range(2000))
                b4.tick()
                with lock4:
                    got4[kind] += 1

    ts4 = [threading.Thread(target=spin4, args=("export",)) for _ in range(2)] + \
        [threading.Thread(target=spin4, args=("archive",))]
    for t in ts4:
        t.start()
    time.sleep(0.4)
    stop4.set()
    for t in ts4:
        t.join(5)
    assert got4["archive"] >= 5 and got4["export"] >= 5, got4
    print("per call and urgent: three calls get about three shares, one is not starved; "
          "urgent work goes first and keeps its place; no idle or urgent debt starvation  OK")


def test_loop_first():
    """Work defers to a late event loop: it sleeps until the loop beats, at most YIELD_S
    each time (a loop that never beats again does not stop it), without spinning."""
    b = B.Budget(slots=1)

    class StuckLoop:   # (running, but it never runs a callback again)
        def is_running(self):
            return True
    b._loop, b._beating, b._beat_at = StuckLoop(), True, B._clock() - 1.0
    cpu0, t0 = time.process_time(), time.monotonic()
    with b.slot("export"):
        end = t0 + 0.5
        while time.monotonic() < end:
            b.tick()
            time.sleep(0.001)
    took = time.monotonic() - t0
    assert 0.3 < took < 2.0 and b.yields >= 3, (took, b.yields)
    assert time.process_time() - cpu0 < 0.3, "it waited without spinning"

    async def live():
        loop = asyncio.get_running_loop()
        b.follow(loop)
        b.yields = 0

        def work():
            with b.slot("search"):
                end = time.monotonic() + 0.3
                while time.monotonic() < end:
                    sum(range(5000))
                    b.tick()
        f = loop.run_in_executor(None, work)
        lags = []
        while not f.done():
            t = time.monotonic()
            await asyncio.sleep(0.005)
            lags.append(time.monotonic() - t - 0.005)
            time.sleep(0.02)   # (the loop busy now and then: the work defers to it)
        await f
        return lags
    lags = asyncio.run(live())
    print(f"  live loop: {b.yields} yields, longest timer lag {max(lags) * 1000:.0f} ms")
    assert b.yields >= 1, b.yields
    print("loop first: work sleeps while the loop is late, YIELD_S at most, no spin  OK")


# ---------------------------------------------------------------------------- the load
def build(folder: str, key: str, records: int, size: int, seed: int) -> str:
    st = HistoryStore(os.path.join(folder, key), key, limit=200 * 1024 * 1024, label=key,
                      kind="mapping")
    sid = st.open_session("raw", "10.0.0.5:1", "op", "operator")
    rng = random.Random(seed)
    for i in range(records):
        if i % 2:
            st.to_device(sid, rng.randbytes(size))
        else:
            st.from_device(b"ERR %06d " % i + rng.randbytes(size))
    st.close_session(sid, "client-closed")
    st.close()
    return os.path.join(folder, key)


async def combined(folders: list[str], seconds: float) -> dict:
    loop = asyncio.get_running_loop()
    pool = concurrent.futures.ThreadPoolExecutor(12, thread_name_prefix="load")
    stop = asyncio.Event()
    counts: dict[str, int] = {}
    nbytes: dict[str, int] = {}

    async def echo(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def bridge():   # (a line's traffic on the loop: 100 KB/s both ways)
        r, w = await asyncio.open_connection("127.0.0.1", port)
        chunk = b"x" * 1024
        try:
            while not stop.is_set():
                w.write(chunk)
                await w.drain()
                await r.readexactly(len(chunk))
                await asyncio.sleep(0.005)
        finally:
            w.close()

    def readers():
        return [HistoryReader(f, folder=True) for f in folders]

    async def download(kind: str, name: str, fmt: str, n: int):
        while not stop.is_set():
            r = readers()[n % len(folders)]
            it = hx.iter_export(r, fmt, key="m-x", label="x")
            got = 0
            while not stop.is_set():
                piece = await B.run(pool, kind, next, it, None)
                if piece is None:
                    counts[name] = counts.get(name, 0) + 1
                    break
                got += len(piece)
                nbytes[name] = nbytes.get(name, 0) + len(piece)
                await asyncio.sleep(0)   # (the piece goes to the client)
            it.close()
            r.close()

    async def search():
        while not stop.is_set():
            r = readers()[1]
            await B.run(pool, "search", lambda: r.events(text="ERR 0001", limit=500))
            counts["search"] = counts.get("search", 0) + 1
            r.close()

    def archive_file(r: HistoryReader, out: str) -> None:
        with open(out, "wb") as fh:
            for piece in hx.iter_export(r, "jsonl", key="m-x", label="x"):
                fh.write(piece)

    async def archive(tmp: str):
        while not stop.is_set():
            r = readers()[0]
            await B.run(pool, "archive", archive_file, r, os.path.join(tmp, "a.jsonl"))
            counts["archive"] = counts.get("archive", 0) + 1
            r.close()

    async def replay():
        while not stop.is_set():
            r = readers()[1]
            it = r.iter_events()
            while not stop.is_set():
                batch = await B.run(pool, "replay", lambda: [e for _i, e in zip(range(200), it)])
                if not batch:
                    counts["replay"] = counts.get("replay", 0) + 1
                    break
                nbytes["replay"] = nbytes.get("replay", 0) + sum(len(e.payload) for e in batch)
            it.close()
            r.close()

    lags: list[float] = []

    async def probe():   # (as /healthz: a request answered on the loop)
        r, w = await asyncio.open_connection("127.0.0.1", port)
        try:
            while not stop.is_set():
                t = time.monotonic()
                w.write(b"?")
                await w.drain()
                await r.readexactly(1)
                lags.append(time.monotonic() - t)
                await asyncio.sleep(0.05)
        finally:
            w.close()

    tmp = tempfile.mkdtemp(prefix="s2n_budget_out_")
    tasks = [asyncio.ensure_future(bridge()) for _ in range(BRIDGES)]
    await asyncio.sleep(0.5)
    tasks += [asyncio.ensure_future(c) for c in (
        download("export", "text", "text", 0), download("export", "jsonl", "jsonl", 1),
        download("export", "text2", "text", 1), download("relay", "relay", "jsonl", 0),
        search(), search(), archive(tmp), replay(), probe())]
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait(tasks, timeout=30)
    server.close()
    pool.shutdown(wait=True)
    shutil.rmtree(tmp, ignore_errors=True)
    return {"lags": lags, "counts": counts, "bytes": nbytes, "loop": loop}


def test_combined_load():
    folder = tempfile.mkdtemp(prefix="s2n_budget_")
    try:
        folders = [build(folder, "m-a00000000001", 600, 4096, 1),
                   build(folder, "m-a00000000002", 3000, 512, 2)]
        saved = B.BUDGET
        results = {}
        for name, budget in (("without", B.Budget(slots=64)), ("with", B.Budget())):
            if name == "without":
                budget._late = lambda now, late_s=0.0: False   # (no deferring either)
            B.BUDGET = budget
            try:
                out = asyncio.run(combined(folders, LOAD_S))
            finally:
                B.BUDGET = saved
            lags = out["lags"]
            results[name] = (statistics.median(lags), max(lags), out)
            print(f"  {name} the budget: loop lag median {statistics.median(lags) * 1000:.0f} ms"
                  f", max {max(lags) * 1000:.0f} ms; done {out['counts']}; MB "
                  f"{ {k: round(v / 1e6, 1) for k, v in out['bytes'].items()} }; "
                  f"waits {budget.stats()}")
        median, most, out = results["with"]
        assert median < LAG_MAX, f"the event loop lagged {median:.3f} s (median)"
        assert most < 10 * LAG_MAX, f"the event loop lagged {most:.3f} s once"
        for kind in ("text", "jsonl", "relay", "replay"):
            assert out["bytes"].get(kind, 0) > 0, (kind, out["bytes"])
        for kind in ("search", "archive"):
            assert out["counts"].get(kind, 0) >= 1, (kind, out["counts"])
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("combined load: the event loop stays responsive and every kind gets work done  OK")


if __name__ == "__main__":
    test_places()
    test_still_holder()
    test_fair_kinds()
    test_per_call_and_urgent()
    test_loop_first()
    test_combined_load()
    print("\nPASS: the traffic history's shared CPU budget")
