"""The CAN hub (ser2netweb/can/hub.py): what counts as another setting than the wanted one,
and what many identifiers, waiting sends and audit records cost.

Checked: a bit rate within 1 % is the same (83000 runs at 83333, 666667 at 666666), segments
decide the rate, also in the diagnosis; an adapter without a berr-reporting mode is set up
without it, whether its driver tells that or only refuses, once, and it is no difference;
another refusal keeps its reason; the identifier table is copied in slices, so a frame gets
through while thousands of identifiers are listed, and `brief` rows say the same; a session
that takes no frames gets its events; a user's sends give one audit record at once and one per
TX_AUDIT_S; the state event tells that transmission was switched on or off.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_hub_settings.py
"""
import dataclasses
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import diag
from ser2netweb.can import hub as hub_mod
from ser2netweb.can.backend import BackendError, BusSettings, NotSupported, RawRx
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import TxRequest
from ser2netweb.can.hub import CanHub, CollectSink
from ser2netweb.can.sim import SimBackend, SimBus, SimNode

RATE = 125000


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _hub(name, factory=None, audit=None, bus=None, start=True, **extra):
    log = logging.getLogger(f"test_can_hub_settings.{name}")
    log.propagate = False
    log.handlers = [logging.NullHandler()]
    cfg = CanBusConfig.from_dict({
        "name": name, "adapter": {"backend": "sim", "channel": name},
        "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": False, **(bus or {})},
        "tx": {"enabled": True}, **extra})
    hub = CanHub(cfg, log=log, backend_factory=factory, audit=audit)
    hub.reopen_s = 0.1
    if start:
        hub.start()
        assert _wait(lambda: hub.state == "running"), hub.snapshot()
    return hub


def _done(hub, name, *peers):
    hub.stop()
    for p in peers:
        p.close()
    SimBus.discard(name)


def _req(can_id, ref=0):
    return TxRequest(ref, can_id, 0, 1, b"\x01", 0, 0)


def test_rates():
    differ = hub_mod.settings_differ
    seg = dict(tq=100, prop_seg=13, phase_seg1=16, phase_seg2=10)   # 250 kbit/s
    fast = dict(fd=True, data_tq=25, data_prop_seg=7, data_phase_seg1=7, data_phase_seg2=5)
    for wanted, actual, want in (
            (BusSettings(bitrate=83000), BusSettings(bitrate=83333), False),
            (BusSettings(bitrate=666667), BusSettings(bitrate=666666), False),
            (BusSettings(bitrate=500000), BusSettings(bitrate=490000), True),
            (BusSettings(bitrate=500000, **seg), BusSettings(bitrate=250000, **seg), False),
            (BusSettings(bitrate=500000, **seg), BusSettings(bitrate=500000), True),
            # (what a backend without its own reading tells: the settings as given)
            (BusSettings(bitrate=500000, **seg), BusSettings(bitrate=500000, **seg), False),
            (BusSettings(bitrate=0, **seg), BusSettings(bitrate=250000), False),
            (BusSettings(data_bitrate=5000000, **fast),
             BusSettings(fd=True, data_bitrate=2000000), False),
            (BusSettings(data_bitrate=2000000, **fast),
             BusSettings(fd=True, data_bitrate=5000000), True)):
        assert differ(wanted, actual) is want, (wanted, actual)
    as_dict = dataclasses.asdict
    rows = diag._differences(as_dict(BusSettings(bitrate=500000, **seg)),
                             as_dict(BusSettings(bitrate=125000)))
    assert rows == [("bitrate", "250000", "125000")], rows
    assert not diag._differences(as_dict(BusSettings(bitrate=500000, **seg)),
                                 as_dict(BusSettings(bitrate=250000, **seg)))
    print("bit rates: within 1 % is the same, segments decide  OK")


class NoBerr(SimBackend):
    """An adapter whose driver has no berr-reporting mode, and says so or does not."""
    tells, error, asked = True, NotSupported("The adapter can't do berr-reporting mode."), None

    def apply(self, settings):
        self.asked.append(settings.berr_reporting)
        if settings.berr_reporting:
            raise self.error
        if settings.one_shot:
            raise NotSupported("The adapter can't do one-shot mode.")
        super().apply(settings)

    def link_info(self):
        link = super().link_info()
        link.detail["ctrlmode_supported"] = ["fd"]
        if not self.tells:
            del link.detail["ctrlmode_supported"]
        s = link.settings
        return dataclasses.replace(
            link, caps=link.caps - {"berr-reporting"},
            settings=dataclasses.replace(s, berr_reporting=False,
                                         bitrate=s.bitrate if self.asked.count(False) else 1))


def test_no_berr_reporting():
    refused = BackendError("Changing the settings of can0 failed: Operation not supported.")
    for n, (tells, error, asked) in enumerate((
            (True, None, [False]), (False, NotSupported("no"), [True, False]),
            (False, refused, [True, False]))):
        name, tries = f"hub-berr{n}", []
        kind = type("K", (NoBerr,), {"tells": tells, "error": error, "asked": tries})
        hub = _hub(name, factory=lambda b, kind=kind: kind(b), bus={"berr_reporting": True})
        st = hub.snapshot()["settings"]
        assert tries == asked and not st["warning"] and not st["differs"], (n, tries, st)
        assert st["wanted"]["berr_reporting"] is True
        admin = hub.open_session("api", "root", "admin", "", True, CollectSink())
        base = BusSettings(bitrate=RATE, listen_only=False)
        result = hub.settings_set(admin, base)
        assert result["ok"] and not result["differs"] and tries == [*asked, False], (n, tries)
        result = hub.settings_set(admin, dataclasses.replace(base, one_shot=True))
        assert not result["ok"] and "one-shot" in result["warning"], result
        _done(hub, name)
    print("no berr-reporting mode: the adapter is set up without it, no difference shown  OK")


def test_ids_let_the_reader_through():
    name = "hub-ids"
    hub = _hub(name, start=False)
    now = time.time_ns()
    for k in range(70):   # (each identifier with a full list of periods)
        hub._handle([RawRx(now + k * 1_000_000, 0, i, 0, 1, b"\x01", False, 0)
                     for i in range(2048)])
    held, longest = hub._deliver_lock, [0.0, 0]

    class Timed:
        def __enter__(self):
            held.acquire()
            self.t0 = time.perf_counter()

        def __exit__(self, *_a):
            longest[0] = max(longest[0], time.perf_counter() - self.t0)
            longest[1] += 1
            held.release()
    hub._deliver_lock = Timed()
    # (perf_counter: a thread's CPU time ticks in 15.6 ms steps on Windows. A busy computer
    # stretches a run, so the best of a few counts)
    runs = []
    for _ in range(20):
        longest[:] = [0.0, 0]
        t0 = time.perf_counter()
        rows = hub.ids()
        runs.append((longest[0] / (time.perf_counter() - t0), longest[1]))
        if runs[-1][0] < 1 / 3:
            break
    assert min(n for _part, n in runs) >= 8 and min(runs)[0] < 1 / 3, runs
    hub._deliver_lock = held
    assert [r["can_id"] for r in rows] == list(range(2048))
    r = rows[5]
    assert (r["count"], r["period_min_ms"], r["period_avg_ms"], r["period_max_ms"], r["id"],
            r["data"], r["len"]) == (70, 1.0, 1.0, 1.0, "005", "01", 1), r
    brief = hub.ids(brief=True)
    assert brief == [{k: r[k] for k in ("can_id", "count", "tx", "timeout")} for r in rows]
    assert [r["can_id"] for r in hub.ids(only=[7, 3, 9999])] == [3, 7]
    print("identifiers: thousands are listed in slices, the reader waits for one at most  OK")


def test_a_session_without_frames():
    name = "hub-noframes"
    peer = SimNode(name, "peer", RATE)
    hub = _hub(name)
    calls = []

    class Sink(CollectSink):
        def frames(self, batch):
            calls.append(batch)
    s = hub.open_session("api", "ann", "operator", "", True, Sink(), want_frames=False)
    hub.submit(s, [_req(0x100, 1)])
    assert s.sink.wait(lambda k: k.of_kind("tx"), 5)
    peer.send(0x200, b"\x01")
    assert _wait(lambda: hub.snapshot()["totals"]["rx"] == 1)
    assert not calls and s.rx_frames == 0
    _done(hub, name, peer)
    print("a session that takes no frames gets its results only  OK")


def test_send_records():
    name = "hub-sends"
    peer, audit = SimNode(name, "peer", RATE), []
    hub = _hub(name, audit=lambda *a: audit.append(a))

    def send(can_id):   # (a REST call: a session of its own)
        s = hub.open_session("api", "ann", "operator", "10.0.0.8", True, CollectSink())
        hub.submit(s, [_req(can_id, 1)])
        assert s.sink.wait(lambda k: k.of_kind("tx"), 5)
        hub.close_session(s)

    def sent():
        return [a[2] for a in audit if a[1] == "can_send"]
    for i in range(20):
        send(0x100 + i % 2)
    assert sent() == ["1 frame(s), ids 100"], sent()
    hub._tx_audited = {k: at - hub_mod.TX_AUDIT_S for k, at in hub._tx_audited.items()}
    hub._flush_tx_audit()
    assert sent()[1:] == ["19 frame(s), ids 100, 101"], sent()
    send(0x102)
    assert len(sent()) == 2
    hub.stop()
    assert sent()[2:] == ["1 frame(s), ids 102"], "what waits is written at the stop"
    _done(hub, name, peer)
    print("send records: the first at once, then one per minute with what came since  OK")


def test_transmission_switched_is_told():
    name = "hub-txon"
    hub = _hub(name)
    sink = CollectSink()
    hub.open_session("web", "bob", "viewer", "", False, sink)
    bus = CanBusConfig.from_dict({**hub.bus.to_dict(), "tx": {"enabled": False}})
    assert hub.update(bus)
    assert sink.wait(lambda k: any(e["tx"]["enabled"] is False for e in k.of_kind("state")), 5)
    _done(hub, name)
    print("the state event tells that transmission was switched off  OK")


def main():
    assert threading.current_thread() is threading.main_thread()
    test_rates()
    test_no_berr_reporting()
    test_ids_let_the_reader_through()
    test_a_session_without_frames()
    test_send_records()
    test_transmission_switched_is_told()
    print("\nPASS: CAN settings compared, and the costs of many")


if __name__ == "__main__":
    main()
