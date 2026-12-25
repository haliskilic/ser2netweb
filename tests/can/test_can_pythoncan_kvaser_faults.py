"""The python-can backend's Kvaser side (ser2netweb/can/pythoncan.py: KvaserLink and the
backend's Kvaser paths) when CANlib fails or the channel runs other settings, on python-can's
own KvaserBus over the CANlib stand-in (tests/_fake_canlib.py).

Checked: a thread that gets no status handle of its own reads the status through the
write handle (and says why); a status handle opened while the link closed is closed again;
status handles that fail to close; a CANlib that loses its channel count; the status
handle's status call failing at the open (the write handle is used, the status is
"unknown", or bus-off while held); the settings read back as segments (classic and both
CAN FD phases); what the channel runs that this bus did not ask for, held by another
program (CAN FD data bit rate, sample point, the driver off, silent mode); the clock
offset measured again (and a timer that fails); the echo matching's depth and its limit,
also after a burst was lost and after bus-offs;
restarts whose calls fail, a restart after bus-off that fails, setting the channel up again
after another program let go that fails; the LEDs when CANlib fails; a read that fails
(the bus closes, it opens again) and a batch cut at 256 frames; a DLC of 9..15 where the
handles can't send one; the open's refusals (a serial or channel that is no number, no CAN
FD, exclusive access, no quanta, a channel count CANlib can't give, canOpenChannel
failing, a handle that refuses the driver mode, a mode known only after the open); manage
off on a CAN FD channel; one-shot stored; open() on an open bus.
The real CANlib is not on the test machines. Run: python3 tests/can/test_can_pythoncan_kvaser_faults.py
"""
import contextlib
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need

from ser2netweb.can import errframe
from ser2netweb.can import kvaser as kv
from ser2netweb.can import pythoncan as pc
from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotPermitted,
                                    NotSupported, make_backend)
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import F_RAW_DLC_SHIFT

logging.getLogger("can").setLevel(logging.ERROR)
LOG = []


@contextlib.contextmanager
def kvaser_fake(**kw):
    import can.interfaces.kvaser.canlib as kvmod

    from tests._fake_canlib import FakeCanlib
    fake = FakeCanlib(**kw)
    fake.install(kvmod)
    saved_bits = kv.ULONG_BITS
    kv.ULONG_BITS = fake.ulong_bits
    try:
        yield fake
    finally:
        kv.ULONG_BITS = saved_bits
        fake.uninstall()


def kvaser_backend(channel="0", serial=None, **bus):
    cfg = CanBusConfig(name="test")
    cfg.adapter.backend = "pythoncan"
    cfg.adapter.pythoncan.interface = "kvaser"
    cfg.adapter.pythoncan.channel = channel
    if serial is not None:
        cfg.adapter.match.serial = serial
    bus.setdefault("listen_only", False)
    for k, v in bus.items():
        setattr(cfg.bus, k, v)
    b = make_backend(cfg, LOG.append)
    assert isinstance(b, pc.PythonCanBackend), b
    return b


def raises(exc_type, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except exc_type as e:
        return e
    raise AssertionError(f"{getattr(fn, '__name__', fn)}{args} did not raise {exc_type.__name__}")


def in_thread(fn, *args):
    """fn(*args) in a thread of its own (a CANlib handle belongs to the thread that opened
    it): its result, or what it raised."""
    out = []

    def run():
        try:
            out.append(fn(*args))
        except BaseException as e:       # (handed back to the caller)
            out.append(e)
    t = threading.Thread(target=run)
    t.start()
    t.join(20)
    assert out, "the thread did not finish"
    return out[0]


def eventually(check, timeout=5.0):
    end = time.monotonic() + timeout
    while True:
        result = check()
        if result or time.monotonic() > end:
            return result
        time.sleep(0.02)


def recv_all(b, count, timeout=5.0):
    out = []
    end = time.monotonic() + timeout
    while len(out) < count and time.monotonic() < end:
        out.extend(b.recv(0.2))
    return out


def status_flags(flags):
    return bool(flags & kv.canOPEN_NO_INIT_ACCESS)


def ours(fake, index=0):
    """python-can's two handles of this bus (not the status handles)."""
    return [h for h in fake.handles_of(index, external=False) if not status_flags(h.flags)]


# ---------------------------------------------------------------------------- status handles
def test_status_handles():
    with kvaser_fake() as fake:
        fake.add_leaf()
        real_open, real_close = fake.f_canOpenChannel, fake.f_canClose
        # a thread that gets no handle of its own: the write handle, and why
        b = kvaser_backend()
        b.open()
        try:
            fake.f_canOpenChannel = lambda ch, flags: (
                kv.canERR_NOHANDLES if status_flags(kv_value(flags)) else real_open(ch, flags))
            info = in_thread(b.link_info)
            assert info.state == "error-active" and info.settings.bitrate == 500_000, info
            assert "canOpenChannel" in info.detail["status_handle_error"], info.detail
            assert "canERR_NOHANDLES" in info.detail["status_handle_error"], info.detail
            # (this very poll read through the write handle: it says so)
            assert info.detail["status_from"] == "write-handle", info.detail
            # from then on (every thread) through python-can's write handle
            for info in (in_thread(b.link_info), b.link_info()):
                assert info.state == "error-active", info
                assert info.detail["status_from"] == "write-handle", info.detail
                assert "canERR_NOHANDLES" in info.detail["status_handle_error"], info.detail
        finally:
            fake.f_canOpenChannel = real_open
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
        # a status handle opened while the link closes is closed again, never kept
        b = kvaser_backend()
        b.open()
        link = b._kv
        try:
            def open_then_close(ch, flags):
                handle = real_open(ch, flags)
                if status_flags(kv_value(flags)):
                    link.close_status_handles()      # (a reopen, meanwhile)
                return handle
            fake.f_canOpenChannel = open_then_close
            before = set(fake.handles)
            e = in_thread(link.status_handle)
            assert isinstance(e, kv.CanlibError) and "the bus was closed" in str(e), e
            assert e.code == kv.canERR_INVHANDLE
            assert set(fake.handles) <= before, (before, fake.handles)
        finally:
            fake.f_canOpenChannel = real_open
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
        # status handles that fail to close: the bus closes anyway
        b = kvaser_backend()
        b.open()
        in_thread(b.link_info)                       # (a second status handle)
        status = [h.id for h in fake.handles_of(0, external=False) if status_flags(h.flags)]
        assert len(status) == 2, status

        def close(hnd):
            if kv_value(hnd) in status:
                raise OSError("access violation")
            return real_close(hnd)
        fake.f_canClose = close
        try:
            b.close()
        finally:
            fake.f_canClose = real_close
        assert b.link_info().state == "stopped" and not ours(fake), fake.handles_of(0)
        assert sorted(h.id for h in fake.handles_of(0)) == sorted(status)
        for hid in status:
            real_close(hid)
        # CANlib can't count its channels for a while: the status goes on
        b = kvaser_backend()
        b.open()
        try:
            fake.failing["canGetNumberOfChannels"] = kv.canERR_DRIVER
            info = in_thread(b.link_info)
            assert info.state == "error-active" and info.detail["canlib_channel"] == 0, info
            assert "status_handle_error" not in info.detail, info.detail
        finally:
            fake.failing.clear()
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
    print("Kvaser status handles: none for a thread (write handle, why), one opened while "
          "the link closed, ones that fail to close, no channel count  OK")


def kv_value(v):
    return int(getattr(v, "value", v) or 0)


def test_status_calls_failing():
    with kvaser_fake() as fake:
        fake.add_leaf()
        # the status call fails right at the open: through the write handle, "unknown"
        fake.failing["canReadStatus"] = kv.canERR_NOT_SUPPORTED
        b = kvaser_backend(restart_ms=0)
        b.open()
        try:
            info = b.link_info()
            assert info.state == "unknown" and info.up, info
            assert info.detail["status_from"] == "write-handle", info.detail
            assert "canReadStatus" in info.detail["status_handle_error"], info.detail
            assert info.detail["unavailable"] == ["status"], info.detail
            assert info.settings.bitrate == 500_000 and info.tec == 0, info
            del fake.failing["canReadStatus"]
            assert b.link_info().state == "error-active"
            # held off the bus after a bus-off: bus-off, also when the status call fails
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            assert b.link_info().state == "bus-off" and b._kv.held
            fake.set_state(0, status=kv.canSTAT_ERROR_ACTIVE, tec=0)
            fake.failing["canReadStatus"] = kv.canERR_HARDWARE
            info = b.link_info()
            assert info.state == "bus-off" and info.detail["held_off"], info
            assert "status" in info.detail["unavailable"], info.detail
        finally:
            fake.failing.clear()
            b.close()
        # the settings can't be read at the open: closed again, said
        fake.failing["canGetBusParams"] = kv.canERR_NOT_SUPPORTED
        b = kvaser_backend()
        e = raises(NotSupported, b.open)
        assert "canGetBusParams" in str(e), e
        fake.failing.clear()
        assert not fake.handles_of(0), fake.handles_of(0)
        assert b.link_info().state == "stopped"
    print("Kvaser status calls failing: write handle at the open, unknown, held bus-off, "
          "settings unreadable at the open  OK")


# ---------------------------------------------------------------------------- settings
def test_settings_read_back():
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        # the segments of a classic bit: 16 quanta of 125 ns
        b = kvaser_backend(tq=125, prop_seg=5, phase_seg1=6, phase_seg2=4)
        b.open()
        try:
            assert leaf.params == (500_000, 11, 4, 2), leaf.params
            info = b.link_info()
            s = info.settings
            assert (s.bitrate, s.tq, s.prop_seg, s.phase_seg1, s.phase_seg2) == (
                500_000, 125, 0, 11, 4), s
            assert not info.detail["warnings"] and info.detail["init_access"] is True, info.detail
        finally:
            b.close()
        # both CAN FD phases from their segments, at 80 MHz: 500 kbit/s and 2 Mbit/s
        b = kvaser_backend(fd=True, tq=25, prop_seg=33, phase_seg1=30, phase_seg2=16,
                           data_tq=25, data_prop_seg=7, data_phase_seg1=7, data_phase_seg2=5)
        b.open()
        try:
            assert leaf.params[:3] == (500_000, 63, 16) and leaf.fd_params[:3] == (
                2_000_000, 14, 5), (leaf.params, leaf.fd_params)
            s = b.link_info().settings
            assert (s.tq, s.phase_seg1, s.phase_seg2) == (25, 63, 16), s
            assert (s.data_bitrate, s.data_tq, s.data_prop_seg, s.data_phase_seg1,
                    s.data_phase_seg2) == (2_000_000, 25, 0, 14, 5), s
            assert s.fd and s.tdc_mode == "auto", s
        finally:
            b.close()
    print("Kvaser settings read back as segments: classic, both CAN FD phases  OK")


def test_settings_held_elsewhere():
    """Another program holds the channel's settings (init access): what it runs that this
    bus did not ask for is said."""
    cases = (
        ({"bitrate": 500_000, "fd": True}, {"fd": True, "data_bitrate": 4_000_000},
         "The channel's CAN FD data phase runs at 2000000 bit/s, not 4000000"),
        ({"bitrate": 500_000}, {"sample_point": 0.75}, "The channel samples at 87.5%, not 75.0%"),
        ({"bitrate": 500_000, "mode": kv.canDRIVER_OFF}, {}, "driver (transceiver) is off"),
        ({"bitrate": 500_000, "mode": kv.canDRIVER_SILENT}, {}, "The channel is in silent mode"),
    )
    for theirs, mine, words in cases:
        with kvaser_fake() as fake:
            fake.add_leaf()
            fake.external_open(0, **theirs)
            b = kvaser_backend(**mine)
            LOG.clear()
            b.open()
            try:
                info = b.link_info()
                assert any(words in w for w in info.detail["warnings"]), (words, info.detail)
                assert any(words in line for line in LOG), (words, LOG)
                if "data phase" in words:
                    assert info.detail["init_access"] is False, info.detail
                    e = raises(NotPermitted, b.apply, BusSettings(
                        fd=True, bitrate=500_000, data_bitrate=4_000_000, listen_only=False))
                    assert words in str(e), e
                else:
                    assert info.detail["init_access"] is None, info.detail   # (shared)
            finally:
                b.close()
    print("Kvaser settings another program holds: data bit rate, sample point, driver off, "
          "silent mode  OK")


# ---------------------------------------------------------------------------- clock, echoes
def test_clock_resync():
    with kvaser_fake() as fake:
        fake.add_leaf()
        b = kvaser_backend()
        b.open()
        try:
            link = b._kv
            assert link._next_sync > time.monotonic() + pc.RESYNC_S - 2
            link._next_sync = 0.0                # (RESYNC_S has passed)
            fake.inject(0, 0x1, b"\x01")
            got = recv_all(b, 1)
            assert got and abs(got[0].ts - time.time_ns()) < 2 * 10**9, got
            assert link._next_sync > time.monotonic() + pc.RESYNC_S - 2, link._next_sync
            # the device clock runs with the computer's: next to nothing to correct
            assert abs(link.clock.drift_ns) < 10**9, link.clock.drift_ns
            # the timer can't be read: nothing changes, and the next try is RESYNC_S later
            fake.failing["kvReadTimer"] = kv.canERR_HARDWARE
            link._next_sync, offset = 0.0, link.clock.offset_ns
            link.clock.drift_ns = 123
            fake.inject(0, 0x2, b"\x02")
            assert recv_all(b, 1)[0].can_id == 0x2
            assert link.clock.offset_ns == offset and link.clock.drift_ns == 123
            assert link._next_sync > time.monotonic() + pc.RESYNC_S - 2
            assert b.link_info().detail["clock_drift_us"] == 0
        finally:
            fake.failing.clear()
            b.close()
    print("Kvaser clock offset measured again every RESYNC_S; a timer that fails changes "
          "nothing  OK")


def test_echo_matching():
    with kvaser_fake() as fake:
        fake.add_leaf()
        b = kvaser_backend()
        b.open()
        try:
            link = b._kv
            for i in range(pc.MAX_PENDING + 3):
                link.expect((i, 0, 1, b"\x01"))
            assert len(link.pending) == pc.MAX_PENDING and link.skipped == 3, link.skipped
            assert link.pending[0][1] == (3, 0, 1, b"\x01")
            link.forget_pending()
            assert not link.pending and link.skipped == 3 + pc.MAX_PENDING
            link.skipped = 0
            keys = [(0x100 + i, 0, 1, bytes([i])) for i in range(pc.MATCH_DEPTH + 4)]
            tokens = [link.expect(k) for k in keys]
            assert not link.match(keys[pc.MATCH_DEPTH + 1]), "looked deeper than MATCH_DEPTH"
            assert not link.match((0x999, 0, 1, b"\x00"))
            assert link.match(keys[3]) and link.skipped == 3, link.skipped
            assert [k for _t, k in link.pending] == keys[4:]
            link.unexpect(tokens[10])
            link.unexpect(object())                       # (one that is not there)
            assert [k for _t, k in link.pending] == keys[4:10] + keys[11:]
            assert link.match(keys[17]) and link.skipped == 3 + 12, link.skipped
            info = b.link_info()
            assert info.detail["lost_echoes"] == 15 and \
                info.detail["pending_echoes"] == len(keys) - 18, info.detail
        finally:
            b.close()
    print("Kvaser echo matching: at most MAX_PENDING waiting, MATCH_DEPTH deep, the ones "
          "skipped counted  OK")


def test_echoes_after_lost_frames():
    """A full burst and window whose echoes never come: the next frame's echo is still told as
    this bus's own; at a bus-off the ones waiting are forgotten (the controller drops them)."""
    from ser2netweb.can import scheduler
    lost = scheduler.BURST_MAX + scheduler.WINDOW_MAX

    def own_after(bus_off):
        with kvaser_fake() as fake:
            leaf = fake.add_leaf()
            b = kvaser_backend(restart_ms=60_000)
            b.open()
            try:
                b.link_info()
                for _round in range(3 if bus_off else 1):
                    with fake.lock:
                        leaf.ack = False
                    for i in range(lost):
                        b.send(0x100, 0, 2, i.to_bytes(2, "big"))
                    with fake.lock:
                        leaf.tx.clear()
                        leaf.status = kv.canSTAT_BUS_OFF if bus_off else leaf.status
                    b.link_info()
                    if bus_off:
                        assert not b._kv.pending, len(b._kv.pending)
                    with fake.lock:
                        leaf.status, leaf.ack = kv.canSTAT_ERROR_ACTIVE, True
                    b.link_info()
                b.send(0x100, 0, 2, b"\xff\xff")
                got = []
                assert eventually(lambda: got.extend(b.recv(0.1)) or
                                  any(f.data == b"\xff\xff" for f in got))
                return [f.own for f in got if f.data == b"\xff\xff"]
            finally:
                b.close()

    assert own_after(False) == [True], "a frame of this bus taken for another program's"
    assert own_after(True) == [True], "a frame of this bus taken for another program's"
    print("Kvaser echoes: known again after a burst was lost, and after bus-offs  OK")


# ---------------------------------------------------------------------------- control
def test_restart_faults():
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        b = kvaser_backend(restart_ms=0)
        b.open()
        try:
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            assert b.link_info().state == "bus-off" and b._kv.held
            # the handles can't be taken off the bus, nor the timer read: it restarts anyway
            fake.failing.update(canBusOff=kv.canERR_HARDWARE, kvReadTimer=kv.canERR_HARDWARE)
            b.restart()
            assert b.restarts == 1 and not b._kv.held and all(h.on_bus for h in ours(fake))
            assert leaf.status == kv.canSTAT_ERROR_ACTIVE
            got = recv_all(b, 1)
            assert len(got) == 1 and got[0].can_id & errframe.CAN_ERR_RESTARTED, got
            fake.failing.clear()
            # the handles can't go on the bus again: said
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            assert b.link_info().state == "bus-off" and b._kv.held
            fake.failing["canBusOn"] = kv.canERR_HARDWARE
            e = raises(BackendError, b.restart)
            assert "The Kvaser channel did not restart" in str(e) and "canBusOn" in str(e), e
            assert b.restarts == 1
            del fake.failing["canBusOn"]
            b.restart()
            assert b.restarts == 2 and b.link_info().state == "error-active"
        finally:
            fake.failing.clear()
            b.close()
        # restart_ms: the restart after bus-off fails, logged; the bus stays bus-off
        b = kvaser_backend(restart_ms=50)
        b.open()
        try:
            assert b.link_info().state == "error-active"
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            fake.failing["canBusOn"] = kv.canERR_HARDWARE
            LOG.clear()
            assert eventually(lambda: b.link_info() and any(
                "Restart after bus-off failed" in line for line in LOG)), LOG
            assert b.restarts == 0
            del fake.failing["canBusOn"]
            assert eventually(lambda: b.link_info() and b.restarts == 1), b.restarts
        finally:
            fake.failing.clear()
            b.close()
        b = kvaser_backend()
        e = raises(AdapterMissing, b.restart)               # (never opened)
        assert "not open" in str(e), e
    print("Kvaser restarts: off-bus and timer calls failing, on-bus failing (said, then "
          "done), after restart_ms failing (logged, then done)  OK")


def test_identify_faults():
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        b = kvaser_backend()
        b.open()
        real_open = fake.f_canOpenChannel
        try:
            before = set(fake.handles)
            fake.f_canOpenChannel = lambda ch, flags: (
                kv.canERR_NOHANDLES if status_flags(kv_value(flags)) else real_open(ch, flags))
            e = raises(BackendError, b.identify, 1)
            assert "The adapter's LEDs did not light up" in str(e), e
            assert "canERR_NOHANDLES" in str(e), e
            fake.f_canOpenChannel = real_open
            fake.failing["kvFlashLeds"] = kv.canERR_NOT_SUPPORTED
            e = raises(BackendError, b.identify, 1)
            assert "LEDs did not light up" in str(e) and "kvFlashLeds" in str(e), e
            assert eventually(lambda: set(fake.handles) == before), "its handle is closed"
            assert leaf.leds == []
        finally:
            fake.f_canOpenChannel = real_open
            fake.failing.clear()
            b.close()
    print("Kvaser identify: no handle for it, LEDs refused: said, its handle closed  OK")


# ---------------------------------------------------------------------------- reception
def test_reception_faults():
    with kvaser_fake() as fake:
        fake.add_leaf()
        b = kvaser_backend()
        b.open()
        try:
            # one frame and 200 overruns: 401 to deliver; a batch is never more than 256
            fake.inject(0, 0x100, b"")
            for _ in range(200):
                fake.inject(0, 0x500, b"", flags=kv.canMSG_STD | kv.canMSGERR_HW_OVERRUN)
            sizes, frames = [], []
            while sum(sizes) < 401:
                batch = b.recv(2.0)
                assert batch, sizes
                sizes.append(len(batch))
                frames += batch
            assert sizes[0] == 256 and max(sizes) == 256 and sum(sizes) == 401, sizes
            assert frames[0].can_id == 0x100 and sum(f.dropped for f in frames) == 200
            assert [f.can_id for f in frames[1:5]] == [
                errframe.CAN_ERR_FLAG | errframe.CAN_ERR_CRTL, 0x500] * 2, frames[1:5]
            # reading fails: the bus is closed (the hub's watcher opens it again)
            LOG.clear()
            fake.failing["canReadWait"] = kv.canERR_HARDWARE
            e = raises(AdapterMissing, b.recv, 1.0)
            assert "The Kvaser channel stopped answering" in str(e), e
            assert "canReadWait" in str(e), e
            assert not fake.handles_of(0, external=False), fake.handles_of(0)
            assert any("stopped answering" in line for line in LOG), LOG
            e = raises(AdapterMissing, b.recv, 0.05)
            assert b.link_info().state == "stopped"
            del fake.failing["canReadWait"]
            b.open()
            fake.inject(0, 0x7, b"\x07")
            assert recv_all(b, 1)[0].can_id == 0x7
        finally:
            fake.failing.clear()
            b.close()
    print("Kvaser reception: batches cut at 256 (the rest next), a read that fails closes "
          "the bus  OK")


def test_large_dlc_refused():
    with kvaser_fake() as fake:
        fake.add_leaf()
        fake.no_large_dlc = True
        b = kvaser_backend(cc_len8_dlc=True)
        b.open()
        try:
            assert b.link_info().detail["large_dlc"] is False
            e = raises(NotSupported, b.send, 0x1, 12 << F_RAW_DLC_SHIFT, 8, bytes(8))
            assert "does not open a channel with canOPEN_ACCEPT_LARGE_DLC" in str(e), e
            assert not fake.wire
            b.send(0x1, 0, 8, bytes(8))
            assert fake.wire and fake.wire[0][2] == 8, fake.wire
        finally:
            b.close()
    print("Kvaser DLC 9..15 where the handles take none: refused, not sent as DLC 8  OK")


# ---------------------------------------------------------------------------- opening
def test_open_refusals():
    with kvaser_fake() as fake:
        leaf = fake.add_leaf(serial=111)
        for kw, cls, words in (
                ({"serial": "abc"}, NotSupported, "Not a Kvaser serial number: 'abc'"),
                ({"serial": "111:x"}, NotSupported, "Not a Kvaser serial number: '111:x'"),
                ({"channel": "one"}, NotSupported, "A Kvaser channel is a number"),
                ({"channel": "²"}, BackendError, "The adapter did not open: ValueError"),
                ({"bitrate": 3_000_000}, NotSupported, "No bit timing for 3000000 bit/s")):
            b = kvaser_backend(**kw)
            e = raises(BackendError, b.open)
            assert isinstance(e, cls) and words in str(e), (kw, e)
            assert words in b.link_info().detail["error"]
        assert not fake.handles_of(0), fake.handles_of(0)
        # CANlib loses its channel count; canOpenChannel fails with "no channels"
        for name, code in (("canGetNumberOfChannels", kv.canERR_DRIVER),
                           ("canOpenChannel", kv.canERR_NOCHANNELS)):
            fake.failing[name] = code
            try:
                e = raises(AdapterMissing, kvaser_backend().open)
            finally:
                fake.failing.clear()
            assert kv.ERROR_NAMES[code] in str(e), e
        assert not fake.handles_of(0), fake.handles_of(0)
        # a Leaf without CAN FD
        leaf.caps &= ~(kv.canCHANNEL_CAP_CAN_FD | kv.canCHANNEL_CAP_CAN_FD_NONISO)
        e = raises(NotSupported, kvaser_backend(fd=True, data_bitrate=2_000_000).open)
        assert "Kvaser Leaf v3, serial 111" in str(e) and "has no CAN FD" in str(e), e
        # another program has it for itself
        with fake.lock:
            fake._open(0, kv.canOPEN_EXCLUSIVE, thread=-1, external=True)
        e = raises(AdapterMissing, kvaser_backend().open)
        assert "open for itself (exclusive access)" in str(e), e
    # a mode known only once the channel is open: refused, the old settings again
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        leaf.caps &= ~kv.canCHANNEL_CAP_CAN_FD_NONISO
        b = kvaser_backend()
        try:
            e = raises(NotSupported, b.apply, BusSettings(
                fd=True, fd_non_iso=True, bitrate=500_000, data_bitrate=2_000_000,
                listen_only=False))
            assert str(e) == "The adapter can't do fd-non-iso mode through CANlib.", e
            info = b.link_info()
            assert b.settings.fd is False and info.up and not info.settings.fd, info
            assert leaf.fd is False, leaf.fd
        finally:
            b.close()
    print("Kvaser open refused: serial / channel no number, no quanta, no channel count, no "
          "channels, no CAN FD, exclusive, a mode known only once open  OK")


def test_open_paths():
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        # a handle that refuses the driver mode: the open goes on
        calls = []

        def refuse_second(name, args):
            if name == "canSetBusOutputControl":
                calls.append(name)
                if len(calls) == 2:
                    raise RuntimeError("this handle refuses")
        fake.before_call = refuse_second
        b = kvaser_backend()
        try:
            b.open()
        finally:
            fake.before_call = None
        try:
            assert len(calls) == 2 and leaf.mode == kv.canDRIVER_NORMAL, calls
            assert b.link_info().state == "error-active"
            # open() on an open bus: closed and opened again
            first = {h.id for h in ours(fake)}
            b.open()
            assert first.isdisjoint(h.id for h in ours(fake)) and len(ours(fake)) == 2
            fake.inject(0, 0x3, b"\x03")
            assert recv_all(b, 1)[0].can_id == 0x3
        finally:
            b.close()
        # one-shot stored: opened, said
        LOG.clear()
        b = kvaser_backend(one_shot=True)
        b.open()
        try:
            warnings = b.link_info().detail["warnings"]
            assert any("One-shot mode is not available" in w for w in warnings), warnings
        finally:
            b.close()
    # manage off on a CAN FD channel another program set up
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        fake.external_open(0, bitrate=500_000, fd=True)
        b = kvaser_backend(manage=False, fd=True, data_bitrate=4_000_000)
        b.open()
        try:
            mine = [h for h in fake.handles_of(0, external=False) if h.on_bus]   # (python-can's)
            assert len(mine) == 2 and all(h.flags & kv.canOPEN_CAN_FD for h in mine), mine
            assert all(h.flags & kv.canOPEN_NO_INIT_ACCESS for h in mine), mine
            info = b.link_info()
            assert info.settings.fd and info.settings.data_bitrate == 2_000_000, info.settings
            assert not info.detail["warnings"], info.detail     # (manage off: not compared)
        finally:
            b.close()
    print("Kvaser open: a handle refusing the driver mode, open() again, one-shot stored, "
          "manage off on CAN FD  OK")


def test_set_up_again_fails():
    """Another program lets go of the channel's settings, and setting it up with this
    bus's settings fails: logged; it opens with them once it can."""
    with kvaser_fake() as fake:
        leaf = fake.add_leaf()
        fake.external_open(0, bitrate=250_000)
        b = kvaser_backend(bitrate=500_000)
        b.open()
        try:
            info = b.link_info()
            assert info.detail["init_access"] is False and leaf.params[0] == 250_000, info
            with fake.lock:
                for h in [h for h in fake.handles_of(0) if h.external]:
                    fake._close(h)
            b._kv._next_init_probe = 0.0
            fake.failing["canBusOn"] = kv.canERR_HARDWARE
            LOG.clear()
            b.link_info()
            assert any("let go of the Kvaser channel" in line for line in LOG), LOG
            assert any("Setting the channel up again failed" in line for line in LOG), LOG
            assert b.link_info().state == "stopped" and not ours(fake), fake.handles_of(0)
            del fake.failing["canBusOn"]
            b.open()
            info = b.link_info()
            assert leaf.params[0] == 500_000 and info.detail["init_access"] is True, info
        finally:
            fake.failing.clear()
            b.close()
    print("Kvaser set up again after another program let go, failing: logged, opened later  "
          "OK")


def main():
    if not need("can", what="the python-can backend's Kvaser side on a CANlib stand-in"):
        print("\nPASS: python-can backend, Kvaser faults (skipped)")
        return
    test_status_handles()
    test_status_calls_failing()
    test_settings_read_back()
    test_settings_held_elsewhere()
    test_clock_resync()
    test_echo_matching()
    test_echoes_after_lost_frames()
    test_restart_faults()
    test_identify_faults()
    test_reception_faults()
    test_large_dlc_refused()
    test_open_refusals()
    test_open_paths()
    test_set_up_again_fails()
    print("\nPASS: python-can backend, Kvaser faults")


if __name__ == "__main__":
    main()
