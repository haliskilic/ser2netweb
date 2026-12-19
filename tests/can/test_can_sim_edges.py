"""The simulated CAN bus (ser2netweb/can/sim.py): the rarer rules and the test helpers.

Checked: CiA's sample point per bit rate as the controller resolves it (0.75 above
800 kbit/s, 0.8 to 800, 0.875 below); wait_idle() (true once the queues are empty, false
for a lone node that retries forever) and the node list; a closed node can't send; a
one-shot node that loses arbitration gets the lost-arbitration error frame and its frame
back, unsent; an error-passive CAN FD transmitter's frames carry ESI; a listen-only node
takes no part in a destroyed frame (its counter stays); a closed SimBackend's recv() and
link_info(); apply() refuses no bit rate and a data rate below the nominal one, and keeps
settings given before open(); an unknown test mode is refused; set_online() puts a closed
node back on the bus; wait() times out.

Pure Python, no sockets. Run: python3 tests/can/test_can_sim_edges.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can.backend import AdapterMissing, BusSettings, NotSupported
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.errors import CAN_ERR_LOSTARB
from ser2netweb.can.frame import CAN_ERR_FLAG, F_BRS, F_ESI, F_FD
from ser2netweb.can.sim import SimBackend, SimBus, SimNode

RATE = 125000


def _cfg(channel, **bus):
    bus.setdefault("bitrate", RATE)
    bus.setdefault("listen_only", False)
    return CanBusConfig.from_dict({"name": channel, "adapter": {"backend": "sim",
                                                                "channel": channel},
                                   "bus": bus})


def test_resolved_sample_points():
    for rate, sp in ((1_000_000, 0.75), (800_000, 0.8), (600_000, 0.8), (500_000, 0.875),
                     (125_000, 0.875)):
        b = SimBackend(_cfg(f"sim-sp-{rate}", bitrate=rate))
        b.open()
        try:
            s = b.link_info().settings
            assert (s.bitrate, s.sample_point, s.sjw) == (rate, sp, 1), s
        finally:
            b.close()
            SimBus.discard(f"sim-sp-{rate}")
    print("sim: the sample point a controller picks per bit rate (CiA)  OK")


def test_wait_idle_nodes_and_closed_node():
    name = "sim-idle"
    a = SimNode(name, "a", RATE)
    b = SimNode(name, "b", RATE)
    bus = SimBus.get(name)
    assert bus.nodes == ["a", "b"], bus.nodes
    for i in range(5):
        a.send(0x100 + i, bytes([i]))
    assert bus.wait_idle(5)
    assert [r.can_id for r in b.frames()] == [0x100, 0x101, 0x102, 0x103, 0x104]
    b.close()
    assert bus.nodes == ["a"]
    a.send(0x200, b"\x01")          # alone: retried forever, the bus never goes idle
    t0 = time.monotonic()
    assert bus.wait_idle(0.15) is False and time.monotonic() - t0 >= 0.14
    assert a.wait(lambda n: n.tec >= 8, 5) and a.tec >= 8
    assert a.wait(lambda n: False, 0.05) is False
    # a closed node is off the bus: it can't send; set_online() puts it back
    try:
        b.send(0x300, b"")
        raise AssertionError("a closed node sent")
    except AdapterMissing as e:
        assert "'b'" in str(e) and name in str(e), e
    b.set_online(True)
    assert bus.nodes == ["a", "b"]
    assert b.wait(lambda n: any(r.can_id == 0x200 for r in n.frames()), 5), b.received
    assert bus.wait_idle(5)
    a.close()
    b.close()
    SimBus.discard(name)
    print("sim: wait_idle() and its timeout, the node list, a closed node refused and back "
          "with set_online(), wait() timing out  OK")


def test_one_shot_loses_arbitration():
    name = "sim-lostarb"
    bus = SimBus.get(name)
    winner = SimNode(name, "winner", RATE)
    loser = SimNode(name, "loser", RATE, one_shot=True)
    peer = SimNode(name, "peer", RATE)
    bus.hold(True)
    winner.send(0x100, b"\x01")
    loser.send(0x200, b"\x02")
    bus.hold(False)
    assert loser.wait(lambda n: n.sent, 5), "its frame comes back"
    assert [r.can_id for r in loser.sent] == [0x200]
    errors = [r for r in loser.received if r.can_id & CAN_ERR_FLAG]
    assert errors and errors[0].can_id & CAN_ERR_LOSTARB, loser.received
    assert bus.wait_idle(5)
    assert [r.can_id for r in peer.frames()] == [0x100], "the one-shot frame never went"
    for n in (winner, loser, peer):
        n.close()
    SimBus.discard(name)
    print("sim: a one-shot node that loses arbitration gets the lost-arbitration error and "
          "its frame back, unsent  OK")


def test_error_passive_fd_frames_carry_esi():
    name = "sim-esi"
    tx = SimNode(name, "tx", RATE, fd=True, data_bitrate=1_000_000)
    tx.send(0x123, bytes(12), flags=F_FD | F_BRS)
    assert tx.wait(lambda n: n.state == "error-passive", 10), tx.state
    rx = SimNode(name, "rx", RATE, fd=True, data_bitrate=1_000_000)
    assert rx.wait(lambda n: n.frames(), 5), rx.received
    f = rx.frames()[0]
    assert f.flags & F_ESI and f.flags & F_FD and f.length == 12, f
    assert tx.sent and tx.sent[0].flags & F_ESI
    for n in (tx, rx):
        n.close()
    SimBus.discard(name)
    print("sim: an error-passive CAN FD transmitter's frame carries ESI  OK")


def test_listen_only_stays_out_of_destroyed_frames():
    name = "sim-lo"
    tx = SimNode(name, "tx", RATE, restart_ms=60_000)
    spoiler = SimNode(name, "spoiler", RATE * 2)
    quiet = SimNode(name, "quiet", RATE, listen_only=True)
    tx.send(0x100, b"\x01")
    assert tx.wait(lambda n: n.state == "bus-off", 10), tx.state
    assert spoiler.rec == 128 and quiet.rec == 0 and quiet.frames() == [], \
        (spoiler.rec, quiet.rec)
    for n in (tx, spoiler, quiet):
        n.close()
    SimBus.discard(name)
    print("sim: a listen-only node takes no part in destroyed frames  OK")


def test_backend_closed_and_apply():
    name = "sim-closed"
    b = SimBackend(_cfg(name))
    info = b.link_info()
    assert (info.state, info.name, info.hardware) == ("stopped", name,
                                                      f"Simulated CAN bus {name!r}"), info
    assert "fd" in info.caps and info.settings is None
    try:
        b.recv(0.01)
        raise AssertionError("recv() before open()")
    except AdapterMissing as e:
        assert "closed" in str(e), e
    for bad, text in ((BusSettings(bitrate=0), "A bit rate is needed"),
                      (BusSettings(bitrate=500_000, fd=True, data_bitrate=250_000),
                       "must not be below")):
        try:
            b.apply(bad)
            raise AssertionError(f"applied {bad}")
        except NotSupported as e:
            assert text in str(e), e
    b.apply(BusSettings(bitrate=250_000, listen_only=False))   # kept for open()
    b.open()
    assert b.link_info().settings.bitrate == 250_000 and b.link_info().state == "error-active"
    b.close()
    try:
        b.recv(0.01)
        raise AssertionError("recv() after close()")
    except AdapterMissing:
        pass
    try:
        SimNode(name, "odd", RATE, warp_drive=True)
        raise AssertionError("an unknown mode")
    except TypeError as e:
        assert "warp_drive" in str(e), e
    SimBus.discard(name)
    print("sim backend: link_info() and recv() while closed, apply() refusals, settings "
          "kept for open(); an unknown node mode  OK")


def main():
    test_resolved_sample_points()
    test_wait_idle_nodes_and_closed_node()
    test_one_shot_loses_arbitration()
    test_error_passive_fd_frames_carry_esi()
    test_listen_only_stays_out_of_destroyed_frames()
    test_backend_closed_and_apply()
    print("\nPASS: CAN simulated bus, rarer rules")


if __name__ == "__main__":
    main()
