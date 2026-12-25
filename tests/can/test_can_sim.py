"""The simulated CAN bus (ser2netweb/can/sim.py) follows the rules of CAN.

Checked: arbitration by identifier (a base identifier before an extended one with the
same base, data before a remote request, classic before CAN FD); acknowledgement (only by
another active node at the same bit rate; a lone node retries forever and stays error
passive at TEC 128; a listen-only node never acknowledges); a bit rate mismatch and a CAN FD
frame among classic nodes destroy every attempt up to bus-off, the other node's REC stops
at 128; restart after restart_ms or by hand, pending frames dropped; one-shot (an error
frame, then the echo, no retry); the driver-test modes (loopback: back at once, off the
bus; presume-ack: a lone node's frame sent; fd-non-iso: an ISO and a non-ISO node destroy
each other's CAN FD frames with a CRC error; cc-len8-dlc: a DLC of 9..15 only between nodes
in that mode; triple sampling and TDC taken without effect, TDC values within the limits);
the FIFO device queue (TxQueueFull, flush_tx); error frames
in the linux/can/error.h layout with the counters; inject_error; frames take real time at
the bit rate; the SimBackend side of the CanBackend protocol (time stamps, link info,
apply, unplugging, receive overflow counted); settings that give a bit rate of 0 (a time
quantum far too long) are refused, and the bus goes on.

Pure Python, no sockets; the bit rates are low and the timeouts generous.
Run: python3 tests/can/test_can_sim.py
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotSupported,
                                    TxQueueFull)
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.errors import (CAN_ERR_ACK, CAN_ERR_BUSERROR, CAN_ERR_BUSOFF, CAN_ERR_CNT,
                                   CAN_ERR_CRTL, CAN_ERR_CRTL_TX_PASSIVE,
                                   CAN_ERR_CRTL_TX_WARNING, CAN_ERR_PROT, CAN_ERR_PROT_LOC_ACK,
                                   CAN_ERR_RESTARTED, class_names, counters, reported_state,
                                   trusted_counters)
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD,
                                  frame_bits)
from ser2netweb.can.sim import SimBackend, SimBus, SimNode, arbitration_key

RATE = 125000


def _cfg(channel, **bus):
    bus.setdefault("bitrate", RATE)
    bus.setdefault("listen_only", False)
    return CanBusConfig.from_dict({"name": channel, "adapter": {"backend": "sim",
                                                                "channel": channel},
                                   "bus": bus})


def _backend(channel, **kw):
    queue = kw.pop("queue_depth", 138)
    rx = kw.pop("rx_buffer", 200_000)
    b = SimBackend(_cfg(channel, **kw), queue_depth=queue, rx_buffer=rx)
    b.open()
    return b


def _collect(backend, predicate, timeout=5.0):
    """recv() until predicate(list so far) holds; the list."""
    got = []
    deadline = time.monotonic() + timeout
    while not predicate(got) and time.monotonic() < deadline:
        got += backend.recv(0.05)
    return got


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_arbitration_order():
    keys = sorted([(arbitration_key(0x300, 0), "300"),
                   (arbitration_key(0x200 | CAN_EFF_FLAG, 0), "00000200x (base 000)"),
                   (arbitration_key(0x200 << 18 | CAN_EFF_FLAG, 0), "08000000x (base 200)"),
                   (arbitration_key(0x200 << 18 | 1 | CAN_EFF_FLAG, 0), "08000001x"),
                   (arbitration_key(0x200, 0), "200"),
                   (arbitration_key(0x200 | CAN_RTR_FLAG, 0), "200 remote"),
                   (arbitration_key(0x200, F_FD), "200 fd"),
                   (arbitration_key(0x100, 0), "100")])
    assert [k[1] for k in keys] == ["00000200x (base 000)", "100", "200", "200 fd",
                                    "200 remote", "08000000x (base 200)", "08000001x",
                                    "300"], keys
    name = "sim-arb"
    bus = SimBus.get(name)
    rx = SimNode(bus, "rx", RATE)
    a = SimNode(bus, "a", RATE)
    c = SimNode(bus, "c", RATE)
    bus.hold()   # queued meanwhile: they all compete when the bus is let go
    a.send(0x80000200, b"a1")
    a.send(0x40000200, length=2)
    c.send(0x300, b"c1")
    c.send(0x200, b"c2")
    bus.hold(False)
    assert rx.wait(lambda n: len(n.frames()) >= 4, 5), rx.received
    order = [hex(f.can_id) for f in rx.frames()]
    # heads compete: 00000200x (a, base 0) beats 300 (c); then 200 remote (a) beats
    # 300; then c's FIFO
    assert order == ["0x80000200", "0x40000200", "0x300", "0x200"], order
    assert rx.frames()[1].length == 2 and rx.frames()[1].data == b"", "a remote request"
    assert c._node.arbitration_lost >= 2
    SimBus.discard(name)
    print("arbitration: the lowest identifier wins (base before extended, data before "
          "remote, classic before CAN FD); each node's queue stays FIFO  OK")


def test_lone_node_retries_forever_error_passive():
    name = "sim-lone"
    tx = _backend(name, berr_reporting=False)
    tx.send(0x123, 0, 2, b"hi")
    time.sleep(0.4)   # ~0.75 ms an attempt at 125 kbit/s: hundreds of attempts
    info = tx.link_info()
    assert info.state == "error-passive" and info.tec == 128, (info.state, info.tec)
    assert SimBus.get(name).attempts > 100, SimBus.get(name).attempts
    assert info.detail["queued"] == 1 and info.bus_errors > 100, info.detail
    got = tx.recv(0.05)
    assert not [r for r in got if r.own], "no acknowledgement, no echo"
    states = [reported_state(r.can_id, r.data) for r in got if r.can_id & CAN_ERR_FLAG]
    assert states == ["error-warning", "error-passive"], states   # (berr off: state only)
    assert all(trusted_counters(r.can_id, r.data) is not None for r in got
               if r.can_id & CAN_ERR_FLAG and r.can_id & CAN_ERR_CNT), got   # true counters
    # a listen-only node does not acknowledge either
    lo = SimNode(name, "lo", RATE, listen_only=True)
    time.sleep(0.1)
    assert tx.link_info().detail["queued"] == 1 and not lo.frames()
    assert tx.link_info().state == "error-passive"
    # an active node at the same bit rate does
    peer = SimNode(name, "peer", RATE)
    assert peer.wait(lambda n: len(n.frames()) == 1, 3)
    assert lo.wait(lambda n: len(n.frames()) == 1, 3), "listen-only nodes receive"
    echo = _collect(tx, lambda g: any(r.own for r in g))
    assert [r.data for r in echo if r.own] == [b"hi"]
    assert tx.link_info().tec == 127, tx.link_info().tec
    tx.close()
    SimBus.discard(name)
    print("acknowledgement: a lone node retries forever and stays error passive at TEC 128, "
          "a listen-only node never acknowledges, an active one does (TEC -1)  OK")


def test_bitrate_mismatch_goes_bus_off():
    name = "sim-mismatch"
    tx = _backend(name, berr_reporting=False, restart_ms=200)
    other = SimNode(name, "other", 250000)
    tx.send(0x10, 0, 1, b"x")
    tx.send(0x11, 0, 1, b"y")
    got = _collect(tx, lambda g: any(r.can_id & CAN_ERR_BUSOFF for r in g), 5)
    assert tx.link_info().state == "bus-off", tx.link_info()
    assert other.rec == 128 and other.state == "error-passive", (other.rec, other.state)
    assert not other.frames(), "a node at another bit rate sees no frame"
    assert not [r for r in got if r.own]
    busoff = [r for r in got if r.can_id & CAN_ERR_BUSOFF]
    assert counters(busoff[0].can_id, busoff[0].data)[0] == 255, busoff[0]   # (shown max)
    # restart_ms later: error active, counters 0, the pending frames gone
    got = _collect(tx, lambda g: any(r.can_id & CAN_ERR_RESTARTED for r in g), 3)
    info = tx.link_info()
    assert info.state == "error-active" and info.tec == 0 and info.rec == 0, info
    assert info.restarts == 1 and info.detail["queued"] == 0, info.detail
    assert reported_state(got[-1].can_id, got[-1].data) == "error-active"
    tx.close()
    SimBus.discard(name)
    print("bit rate mismatch: every attempt destroyed, TEC up to bus-off, the other node's "
          "REC 128; restart after restart_ms with the queue dropped  OK")


def test_fd_rules():
    name = "sim-fd"
    tx = _backend(name, fd=True, data_bitrate=1000000, berr_reporting=False, restart_ms=0)
    fd_peer = SimNode(name, "fdpeer", RATE, fd=True, data_bitrate=1000000)
    tx.send(0x55, F_FD | F_BRS, 64, bytes(range(64)))
    assert fd_peer.wait(lambda n: len(n.frames()) == 1, 3)
    f = fd_peer.frames()[0]
    assert f.flags & F_FD and f.flags & F_BRS and f.length == 64 and f.data == bytes(range(64))
    # bit rate switch with another data bit rate: destroyed
    fd_peer.close()
    slow_data = SimNode(name, "slowdata", RATE, fd=True, data_bitrate=500000)
    tx.send(0x56, F_FD | F_BRS, 8, bytes(8))
    assert _wait(lambda: tx.link_info().state == "bus-off", 5), tx.link_info()
    assert not slow_data.frames()
    tx.restart()
    assert tx.link_info().state == "error-active"
    # the same frame without the switch only needs CAN FD
    tx.send(0x57, F_FD, 8, bytes(8))
    assert slow_data.wait(lambda n: len(n.frames()) == 1, 3)
    # a classic-only node destroys CAN FD frames
    slow_data.close()
    classic = SimNode(name, "classic", RATE)
    tx.send(0x58, F_FD, 12, bytes(12))
    assert _wait(lambda: tx.link_info().state == "bus-off", 5)
    assert classic.rec == 128 and not classic.frames()
    tx.restart()
    # ... but takes classic frames from an FD node; and a classic node can't send FD at all
    tx.send(0x59, 0, 8, bytes(8))
    assert classic.wait(lambda n: len(n.frames()) == 1, 3)
    classic.send(0x60, bytes(12), flags=F_FD)
    assert classic._node.tx_dropped == 1, "dropped without an echo, as Linux with FD off"
    tx.close()
    SimBus.discard(name)
    print("CAN FD: needs FD at the receivers (and the same data bit rate with BRS), else every "
          "attempt is destroyed; FD frames of a classic node are dropped silently  OK")


def test_one_shot():
    name = "sim-oneshot"
    tx = _backend(name, one_shot=True, berr_reporting=False)
    tx.send(0x42, 0, 3, b"one")
    got = _collect(tx, lambda g: any(r.own for r in g), 3)
    time.sleep(0.05)
    got += tx.recv(0.05)
    assert SimBus.get(name).attempts == 1, "tried once"
    own = [i for i, r in enumerate(got) if r.own]
    assert len(own) == 1 and own[0] > 0, got
    before = got[own[0] - 1]
    assert before.can_id & CAN_ERR_FLAG and before.can_id & CAN_ERR_ACK, before
    assert tx.link_info().detail["queued"] == 0
    # with a partner it goes out normally
    peer = SimNode(name, "peer", RATE)
    tx.send(0x43, 0, 3, b"two")
    assert peer.wait(lambda n: len(n.frames()) == 1, 3)
    got = _collect(tx, lambda g: any(r.own for r in g), 3)
    assert got[-1].own and not any(r.can_id & CAN_ERR_FLAG for r in got[-2:-1]
                                   if r.can_id & CAN_ERR_ACK)
    tx.close()
    SimBus.discard(name)
    print("one-shot: no retry; the failed frame comes back as an echo right after an error "
          "frame (as Kvaser's driver)  OK")


def test_loopback():
    name = "sim-loopback"
    tx = _backend(name, loopback=True, berr_reporting=True)
    peer = SimNode(name, "peer", RATE, berr_reporting=True)
    tx.send(0x77, 0, 3, b"abc")
    got = _collect(tx, lambda g: len(g) >= 2, 3)
    assert [(r.can_id, r.data, r.own) for r in got] == [(0x77, b"abc", True),
                                                        (0x77, b"abc", False)], got
    time.sleep(0.05)
    assert not peer.received and SimBus.get(name).attempts == 0, "nothing on the bus"
    # off the bus: it neither receives nor acknowledges
    peer.send(0x78, b"\x01")
    time.sleep(0.2)
    assert not [r for r in tx.recv(0.05) if not r.can_id & CAN_ERR_FLAG]
    assert peer.state == "error-passive" and not peer.sent, "nobody acknowledged it"
    info = tx.link_info()
    assert info.settings.loopback and info.detail["tx_frames"] == 1, info
    assert "loopback" in info.caps and "loopback" in info.detail["ctrlmode_supported"]
    tx.close()
    peer.close()
    SimBus.discard(name)
    print("loopback: the frame comes back at once as the echo and as received, nothing goes "
          "on the bus, the node neither receives nor acknowledges  OK")


def test_presume_ack():
    name = "sim-presume"
    tx = _backend(name, presume_ack=True, berr_reporting=True)
    lo = SimNode(name, "lo", RATE, listen_only=True)
    tx.send(0x123, 0, 2, b"hi")
    echo = _collect(tx, lambda g: any(r.own for r in g), 3)
    assert [r.data for r in echo if r.own] == [b"hi"], echo
    assert not [r for r in echo if r.can_id & CAN_ERR_FLAG], "no acknowledgement error"
    assert SimBus.get(name).attempts == 1 and tx.link_info().tec == 0
    assert lo.wait(lambda n: len(n.frames()) == 1, 3), "it went on the bus"
    tx.close()
    lo.close()
    SimBus.discard(name)
    print("presume-ack: a lone node's frame counts as sent (no ACK error, sent once)  OK")


def test_lone_node_reports_until_passive():
    """Nobody acknowledges: 16 error frames, then the retries go on without one each."""
    name = "sim-lone"
    tx = _backend(name, berr_reporting=True)
    tx.send(0x123, 0, 1, b"x")
    got = _collect(tx, lambda g: False, 1.0)
    acks = [r for r in got if r.can_id & CAN_ERR_FLAG and r.can_id & CAN_ERR_ACK]
    assert len(acks) == 16 and SimBus.get(name).attempts > 50, (len(acks),
                                                                SimBus.get(name).attempts)
    tx.close()
    SimBus.discard(name)
    print("a lone node: an error frame per try until it is error passive, none after  OK")


def test_fd_non_iso():
    name = "sim-noniso"
    tx = _backend(name, fd=True, data_bitrate=1000000, fd_non_iso=True, berr_reporting=True,
                  restart_ms=0)
    iso = SimNode(name, "iso", RATE, fd=True, data_bitrate=1000000, berr_reporting=True)
    tx.send(0x55, F_FD | F_BRS, 16, bytes(16))
    assert _wait(lambda: tx.link_info().state == "bus-off", 5), tx.link_info()
    assert not iso.frames() and iso.rec == 128, (iso.frames(), iso.rec)
    crc = [r for r in iso.received if r.can_id & CAN_ERR_PROT and r.data[3] == 0x08]
    assert crc, "the receiver reports a CRC error (CAN_ERR_PROT_LOC_CRC_SEQ)"
    # classic frames are the same in both formats
    tx.restart()
    tx.send(0x56, 0, 8, bytes(8))
    assert iso.wait(lambda n: len(n.frames()) == 1, 3)
    iso.close()
    # two non-ISO nodes understand each other
    non = SimNode(name, "noniso", RATE, fd=True, data_bitrate=1000000, fd_non_iso=True)
    tx.send(0x57, F_FD | F_BRS, 64, bytes(range(64)))
    assert non.wait(lambda n: len(n.frames()) == 1, 3)
    tx.close()
    non.close()
    SimBus.discard(name)
    print("fd-non-iso: a CAN FD frame between an ISO and a non-ISO node fails the CRC and is "
          "destroyed with an error frame; classic frames and two non-ISO nodes pass  OK")


def test_cc_len8_dlc_and_others():
    from ser2netweb.can.frame import F_RAW_DLC_SHIFT, raw_dlc
    from ser2netweb.can.sim import TDC_LIMITS
    name = "sim-dlc"
    tx = _backend(name, cc_len8_dlc=True, berr_reporting=False)
    with_dlc = SimNode(name, "with", RATE, cc_len8_dlc=True)
    plain = SimNode(name, "plain", RATE)
    tx.send(0x60, 12 << F_RAW_DLC_SHIFT, 8, bytes(8))
    assert with_dlc.wait(lambda n: len(n.frames()) == 1, 3) and \
        plain.wait(lambda n: len(n.frames()) == 1, 3)
    assert raw_dlc(with_dlc.frames()[0].flags) == 12, "passed through"
    assert raw_dlc(plain.frames()[0].flags) == 0, "read as DLC 8 without cc-len8-dlc"
    echo = _collect(tx, lambda g: any(r.own for r in g), 3)
    assert raw_dlc([r for r in echo if r.own][0].flags) == 12
    # a sender without the mode puts DLC 8 on the wire
    plain.send(0x61, bytes(8), flags=15 << F_RAW_DLC_SHIFT)
    assert with_dlc.wait(lambda n: len(n.frames()) == 2, 3)
    assert raw_dlc(with_dlc.frames()[1].flags) == 0
    # triple sampling and TDC: taken, nothing changes; beyond the limits: refused
    tx.apply(BusSettings(bitrate=RATE, listen_only=False, berr_reporting=False, fd=True,
                         data_bitrate=1000000, triple_sampling=True, tdc_mode="manual",
                         tdcv=10, tdco=20, tdcf=30))
    s = tx.link_info().settings
    assert s.triple_sampling and (s.tdc_mode, s.tdcv, s.tdco, s.tdcf) == ("manual", 10, 20, 30)
    assert tx.link_info().detail["tdc_const"] == TDC_LIMITS
    tx.send(0x62, 0, 1, b"\x01")
    assert plain.wait(lambda n: len(n.frames()) == 2, 3)
    from ser2netweb.can.backend import NotSupported
    try:
        tx.apply(BusSettings(bitrate=RATE, fd=True, tdc_mode="auto", tdco=200))
        raise AssertionError("tdco 200 taken")
    except NotSupported as e:
        assert "tdco 0 to 127" in str(e), e
    # a classic node: what only CAN FD has is not what it runs
    tx.apply(BusSettings(bitrate=RATE, listen_only=False, fd_non_iso=True, tdc_mode="auto",
                         tdco=5))
    s = tx.link_info().settings
    assert not s.fd_non_iso and s.tdc_mode == "" and s.tdco == 0, s
    tx.close()
    with_dlc.close()
    plain.close()
    SimBus.discard(name)
    print("cc-len8-dlc: a DLC of 9..15 passes from and to nodes in that mode, else DLC 8; "
          "triple sampling and TDC taken without effect, TDC values within the limits  OK")


def test_device_queue_and_flush():
    name = "sim-queue"
    tx = _backend(name, queue_depth=5, berr_reporting=False)
    for i in range(5):
        tx.send(0x100 + i, 0, 1, bytes([i]))
    try:
        tx.send(0x200, 0, 0, b"")
        raise AssertionError("a sixth frame fits a queue of five")
    except TxQueueFull as e:
        assert "full" in str(e), e
    assert tx.link_info().detail["queued"] == 5
    tx.flush_tx()
    assert tx.link_info().detail["queued"] == 0
    assert tx.link_info().detail["tx_dropped"] == 5
    # FIFO: with a partner they go out in the order written, not by identifier
    peer = SimNode(name, "peer", RATE)
    for cid in (0x300, 0x100, 0x200):
        tx.send(cid, 0, 0, b"")
    assert peer.wait(lambda n: len(n.frames()) == 3, 3)
    assert [f.can_id for f in peer.frames()] == [0x300, 0x100, 0x200]
    tx.close()
    SimBus.discard(name)
    print("device queue: first in first out, TxQueueFull at its depth, flush_tx() empties it  OK")


def test_error_frames_layout():
    name = "sim-errors"
    tx = _backend(name, berr_reporting=True)
    tx.send(0x7, 0, 0, b"")
    got = _collect(tx, lambda g: any(reported_state(r.can_id, r.data) == "error-passive"
                                     for r in g), 3)
    errors = [r for r in got if r.can_id & CAN_ERR_FLAG]
    bus = [r for r in errors if r.can_id & CAN_ERR_BUSERROR]
    assert bus and all(r.can_id & (CAN_ERR_ACK | CAN_ERR_PROT | CAN_ERR_CNT) for r in bus)
    assert all(r.length == 8 and len(r.data) == 8 for r in errors)
    assert bus[0].data[3] == CAN_ERR_PROT_LOC_ACK, bus[0].data
    tecs = [counters(r.can_id, r.data)[0] for r in bus]
    assert tecs[:3] == [8, 16, 24], tecs
    crtl = [r for r in errors if r.can_id & CAN_ERR_CRTL]
    assert [r.data[1] for r in crtl] == [CAN_ERR_CRTL_TX_WARNING, CAN_ERR_CRTL_TX_PASSIVE], crtl
    assert counters(crtl[0].can_id, crtl[0].data) == (96, 0)
    assert "no-ack" in class_names(bus[0].can_id) and "bus-error" in class_names(bus[0].can_id)
    tx.close()
    SimBus.discard(name)
    print("error frames: linux/can/error.h layout (classes, location, TEC/REC in data[6..7]), "
          "bus errors only with berr-reporting, state changes always  OK")


def test_inject_error():
    name = "sim-inject"
    tx = _backend(name, berr_reporting=False)
    peer = SimNode(name, "peer", RATE)
    SimBus.get(name).inject_error(2)
    tx.send(0x321, 0, 4, b"data")
    assert peer.wait(lambda n: len(n.frames()) == 1, 3)
    assert SimBus.get(name).attempts == 3
    info = tx.link_info()
    assert info.tec == 15 and peer.rec == 1, (info.tec, peer.rec)   # +8 +8 -1 / +1 +1 -1
    tx.close()
    SimBus.discard(name)
    print("inject_error: the next attempts are destroyed (TEC +8, REC +1 each), the frame "
          "goes out on the retry  OK")


def test_frames_take_real_time():
    name = "sim-time"
    tx = _backend(name, berr_reporting=False)
    peer = SimNode(name, "peer", RATE)
    n = 60
    bits = frame_bits(0x100, 0, 8)[0]
    t0 = time.monotonic()
    for i in range(n):
        tx.send(0x100, 0, 8, bytes([i]) * 8)
    assert peer.wait(lambda p: len(p.frames()) == n, 10)
    elapsed = time.monotonic() - t0
    expected = n * bits / RATE
    assert elapsed >= 0.95 * expected, (elapsed, expected)
    assert elapsed < expected + 3.0, (elapsed, expected)
    stamps = [f.ts for f in peer.frames()]
    assert stamps == sorted(stamps)
    tx.close()
    SimBus.discard(name)
    print(f"real time: {n} frames of {bits} bits at {RATE} bit/s took {elapsed * 1000:.0f} ms "
          f"(the wire needs {expected * 1000:.0f})  OK")


def test_manual_restart():
    name = "sim-restart"
    tx = _backend(name, berr_reporting=False, restart_ms=0)
    other = SimNode(name, "other", 500000)
    try:
        tx.restart()
        raise AssertionError("restart() outside bus-off")
    except BackendError as e:
        assert "not in bus-off" in str(e)
    tx.send(0x1, 0, 0, b"")
    assert _wait(lambda: tx.link_info().state == "bus-off", 5)
    time.sleep(0.3)
    assert tx.link_info().state == "bus-off", "restart_ms 0: stays until restart()"
    other.close()
    tx.restart()
    info = tx.link_info()
    assert info.state == "error-active" and info.tec == 0 and info.detail["queued"] == 0
    assert info.restarts == 1
    tx.close()
    SimBus.discard(name)
    print("restart: restart_ms 0 stays in bus-off until restart(); restart() outside bus-off "
          "says so  OK")


def test_backend_protocol():
    name = "sim-proto"
    tx = _backend(name, berr_reporting=False, rx_buffer=50)
    t0 = time.monotonic()
    assert tx.recv(0.2) == [] and time.monotonic() - t0 >= 0.15
    info = tx.link_info()
    assert info.name == name and info.up and info.settings.bitrate == RATE
    assert info.settings.sample_point == 0.875 and info.clock
    assert {"fd", "listen-only", "one-shot", "berr-reporting", "hw-timestamps",
            "tx-flush"} <= info.caps
    peer = SimNode(name, "peer", RATE)
    before = time.time_ns()
    peer.send(0x5, b"\x01")
    got = _collect(tx, lambda g: len(g) == 1, 3)
    assert before <= got[0].ts <= time.time_ns() and got[0].hw > 0, got
    assert not got[0].own and got[0].dropped == 0
    # apply: like down / set / up
    tx.apply(BusSettings(bitrate=250000, listen_only=False, berr_reporting=False))
    assert tx.link_info().settings.bitrate == 250000
    peer.send(0x6, b"\x02")
    got = tx.recv(0.3)
    assert not [r for r in got if not r.can_id & CAN_ERR_FLAG], "other bit rate: not received"
    assert any(reported_state(r.can_id, r.data) == "error-warning" for r in got), got
    peer.flush()
    peer.close()
    tx.apply(BusSettings(bitrate=RATE, listen_only=False, berr_reporting=False))
    # the receive buffer overflows: counted, reported with the next frame
    peer = SimNode(name, "peer2", RATE)
    for i in range(80):
        peer.send(0x10, bytes([i]))
    assert peer.wait(lambda p: len(p.sent) == 80, 10)
    got = _collect(tx, lambda g: len(g) >= 50, 3)
    assert len(got) == 50 and got[0].dropped == 30, (len(got), got[0].dropped)
    # unplugged: AdapterMissing on recv and on open, until it is back
    SimBus.get(name).set_present(False)
    for call in (lambda: tx.recv(0.1), lambda: tx.send(0x1, 0, 0, b""),
                 lambda: _backend(name)):
        try:
            call()
            raise AssertionError("unplugged adapter still works")
        except AdapterMissing as e:
            assert "unplugged" in str(e) or "not open" in str(e), e
    SimBus.get(name).set_present(True)
    tx.close()
    tx = _backend(name)
    tx.close()
    SimBus.discard(name)
    print("SimBackend: recv() waits, stamps (epoch + adapter clock), link info and caps, "
          "apply(), receive overflow counted, unplug -> AdapterMissing  OK")


def test_no_bit_rate_refused():
    """A time quantum so long that the bit rate rounds to 0 is refused (by apply() and
    open()): the bus thread would divide by it and end, and with it the bus."""
    name = "sim-zero-rate"
    tx = _backend(name, berr_reporting=False)
    peer = SimNode(name, "peer", RATE)
    for bad in (BusSettings(tq=1_000_000_000, prop_seg=1, phase_seg1=1, phase_seg2=1,
                            listen_only=False),
                BusSettings(bitrate=RATE, fd=True, data_tq=1_000_000_000, data_prop_seg=1,
                            data_phase_seg1=1, data_phase_seg2=1, listen_only=False)):
        try:
            tx.apply(bad)
            raise AssertionError(f"a bit rate of 0 was taken: {bad}")
        except NotSupported as e:
            assert "bit rate of 0" in str(e), e
    assert tx.link_info().settings.bitrate == RATE
    tx.send(0x7, 0, 1, b"\x07")
    assert peer.wait(lambda p: [f.can_id for f in p.frames()] == [0x7], 3), "the bus goes on"
    try:
        _backend(name, tq=1_000_000_000, prop_seg=1, phase_seg1=1, phase_seg2=1)
        raise AssertionError("an adapter with a bit rate of 0 opened")
    except NotSupported:
        pass
    tx.close()
    peer.close()
    SimBus.discard(name)
    print("settings that give a bit rate of 0 are refused (apply, open); the bus goes on  OK")


def main():
    test_arbitration_order()
    test_lone_node_retries_forever_error_passive()
    test_bitrate_mismatch_goes_bus_off()
    test_fd_rules()
    test_one_shot()
    test_loopback()
    test_presume_ack()
    test_lone_node_reports_until_passive()
    test_fd_non_iso()
    test_cc_len8_dlc_and_others()
    test_device_queue_and_flush()
    test_error_frames_layout()
    test_inject_error()
    test_frames_take_real_time()
    test_manual_restart()
    test_backend_protocol()
    test_no_bit_rate_refused()
    print("\nPASS: the simulated CAN bus")


if __name__ == "__main__":
    main()
