"""What a CAN frame tells by itself (ser2netweb/can/frame.py), the backend an adapter gets
(ser2netweb/can/backend.py) and the bus state an error frame reports (errors.py).

Checked: the flag bits of an identifier (extended, remote, error) and the identifier
without them; the DLC a frame carried (a raw DLC above 8, the CAN FD codes, lengths that
are none); the payload lengths a frame can have and the CAN FD length that holds a
payload; identifiers as text both ways (seeded: every identifier written and read back);
make_backend(): "auto" is SocketCAN on Linux and python-can elsewhere, SocketCAN refused off
Linux with what to choose instead, an unknown backend named; the state an error frame of
the controller reports (back to error active, warning, passive), none for a bus error.

Pure Python. Run: python3 tests/can/test_can_frame_backend.py
"""
import logging
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import backend as backend_mod
from ser2netweb.can import errors as err
from ser2netweb.can import frame as fr
from ser2netweb.can.backend import NotSupported, default_backend, make_backend
from ser2netweb.can.config import CanBusConfig

LOG = logging.getLogger("test_can_frame_backend")


def test_identifier_bits():
    ext, rtr, errf = fr.CAN_EFF_FLAG, fr.CAN_RTR_FLAG, fr.CAN_ERR_FLAG
    assert fr.is_extended(0x18DAF110 | ext) and not fr.is_extended(0x7FF)
    assert fr.is_remote(0x123 | rtr) and not fr.is_remote(0x123)
    assert fr.is_error(errf | err.CAN_ERR_BUSOFF) and not fr.is_error(0x123 | ext)
    assert fr.plain_id(0x18DAF110 | ext | rtr) == 0x18DAF110
    assert fr.plain_id(0x1FFFF923 | rtr) == 0x123, "an 11-bit identifier keeps 11 bits"
    print("identifiers: extended, remote and error bits, the identifier without them  OK")


def test_lengths_and_dlc():
    raw = 13 << fr.F_RAW_DLC_SHIFT
    assert fr.raw_dlc(raw | fr.F_TX) == 13 and fr.raw_dlc(fr.F_FD | fr.F_BRS) == 0
    assert fr.dlc_of(raw, 8) == 13, "a classic frame of 8 bytes that carried DLC 13"
    assert fr.dlc_of(0, 5) == 5 and fr.dlc_of(0, 11) == 8, "classic: at most 8"
    for code, length in enumerate(fr.FD_LENGTHS):
        assert fr.dlc_of(fr.F_FD, length) == code
    assert fr.dlc_of(fr.F_FD, 13) == 15, "a length no CAN FD frame has: the largest code"
    assert [n for n in range(70) if fr.len_ok(n, True)] == list(fr.FD_LENGTHS)
    assert [n for n in range(-2, 12) if fr.len_ok(n, False)] == list(range(9))
    assert [fr.fd_length(n) for n in (0, 8, 9, 13, 33, 48, 49, 64)] == \
        [0, 8, 12, 16, 48, 48, 64, 64]
    assert fr.fd_length(65) == 64 and fr.fd_length(1000) == 64, "64 at most"
    print("lengths: the DLC carried (raw DLC, CAN FD codes), lengths a frame can have, the "
          "CAN FD length that holds a payload (64 at most)  OK")


def test_identifiers_as_text():
    seed = random.randrange(1 << 30)
    rnd = random.Random(seed)
    try:
        for _ in range(2000):
            if rnd.random() < 0.5:
                can_id = rnd.randrange(fr.CAN_SFF_MASK + 1)
            else:
                can_id = rnd.randrange(fr.CAN_EFF_MASK + 1) | fr.CAN_EFF_FLAG
            text = fr.fmt_id(can_id)
            assert len(text) == (9 if can_id & fr.CAN_EFF_FLAG else 3), text
            assert fr.parse_id(text) == can_id and fr.parse_id(" 0x" + text.lower()) == can_id
    except AssertionError:
        print(f"seed {seed}")
        raise
    assert fr.parse_id("0x") == fr.CAN_EFF_FLAG, "the x at the end: 29-bit identifier 0"
    assert fr.parse_id("0x7ffX") == 0x7FF | fr.CAN_EFF_FLAG
    for bad in ("", "x", "0xx", "800", "20000000x", "12g", "123456789", "-1"):
        try:
            fr.parse_id(bad)
            raise AssertionError(f"parsed {bad!r}")
        except ValueError as e:
            assert repr(bad) in str(e), e
    print("identifiers as text: 2000 seeded identifiers written and read back; malformed and "
          "too large ones refused  OK")


def _bus(backend):
    return CanBusConfig.from_dict({"name": "b", "adapter": {"backend": backend,
                                                            "channel": "can0"}})


def test_backend_choice():
    assert default_backend() == ("socketcan" if sys.platform.startswith("linux")
                                 else "pythoncan")
    if sys.platform.startswith("linux"):
        from ser2netweb.can.socketcan import SocketCanBackend
        assert isinstance(make_backend(_bus("auto"), LOG.info), SocketCanBackend)
    saved = backend_mod.sys

    class Windows:
        platform = "win32"

    backend_mod.sys = Windows
    try:
        assert default_backend() == "pythoncan"
        try:
            make_backend(_bus("socketcan"), LOG.info)
            raise AssertionError("SocketCAN off Linux")
        except NotSupported as e:
            assert str(e) == ("SocketCAN adapters are a Linux feature; on this computer "
                              "choose the python-can backend."), e
    finally:
        backend_mod.sys = saved
    bus = _bus("sim")
    bus.adapter.backend = "canopen-magic"
    try:
        make_backend(bus, LOG.info)
        raise AssertionError("an unknown backend")
    except NotSupported as e:
        assert str(e) == "Unknown CAN backend 'canopen-magic'.", e
    print("backends: auto is SocketCAN on Linux and python-can elsewhere; SocketCAN off Linux "
          "refused with what to choose; an unknown one named  OK")


def test_reported_state():
    for status, state in ((err.CAN_ERR_CRTL_ACTIVE, "error-active"),
                          (err.CAN_ERR_CRTL_TX_WARNING, "error-warning"),
                          (err.CAN_ERR_CRTL_RX_PASSIVE | err.CAN_ERR_CRTL_RX_WARNING,
                           "error-passive"),
                          (err.CAN_ERR_CRTL_RX_OVERFLOW, None)):
        assert err.reported_state(*err.error_frame(err.CAN_ERR_CRTL, ctrl=status)) == state, \
            (status, state)
    assert err.reported_state(err.CAN_ERR_FLAG | err.CAN_ERR_CRTL, b"\x00") is None, \
        "a controller error frame too short to say"
    assert err.reported_state(*err.error_frame(err.CAN_ERR_BUSERROR | err.CAN_ERR_PROT)) is None
    assert err.reported_state(*err.error_frame(err.CAN_ERR_RESTARTED)) == "error-active"
    print("error frames: the controller's state (back to active, warning, passive), none for "
          "an overflow, a short frame or a bus error; restarted is active  OK")


def main():
    test_identifier_bits()
    test_lengths_and_dlc()
    test_identifiers_as_text()
    test_backend_choice()
    test_reported_state()
    print("\nPASS: CAN frames, backends, error frame states")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
