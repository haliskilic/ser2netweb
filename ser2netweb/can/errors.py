"""Error frames, laid out as linux/can/error.h has them.

An error frame is a classic frame of 8 bytes with CAN_ERR_FLAG in its identifier. The
other identifier bits say which kinds of error it reports (the classes below), the data
says more: data[0] the bit where arbitration was lost, data[1] the controller's status,
data[2] and data[3] the protocol error and where in the frame it was found, data[4] the
transceiver, data[6] and data[7] the transmit and receive error counters (with
CAN_ERR_CNT). Backends that are not Linux translate their events into this layout.

What a driver fills in differs: Kvaser's kvaser_usb, for one, reports counters and the
state only (no error type, no location), and bus errors only with berr-reporting on."""
from __future__ import annotations

from .frame import CAN_ERR_FLAG

# the classes: bits of the identifier
CAN_ERR_TX_TIMEOUT = 0x001
CAN_ERR_LOSTARB = 0x002   # data[0]: the bit
CAN_ERR_CRTL = 0x004      # data[1]
CAN_ERR_PROT = 0x008      # data[2] type, data[3] location
CAN_ERR_TRX = 0x010       # data[4]
CAN_ERR_ACK = 0x020       # no acknowledgement for a transmitted frame
CAN_ERR_BUSOFF = 0x040
CAN_ERR_BUSERROR = 0x080
CAN_ERR_RESTARTED = 0x100
CAN_ERR_CNT = 0x200       # data[6], data[7]: the counters
CAN_ERR_MASK = 0x1FFFFFFF  # every class (for an error filter)
CAN_ERR_DLC = 8

CLASS_NAMES = {
    CAN_ERR_TX_TIMEOUT: "tx-timeout",
    CAN_ERR_LOSTARB: "lost-arbitration",
    CAN_ERR_CRTL: "controller",
    CAN_ERR_PROT: "protocol",
    CAN_ERR_TRX: "transceiver",
    CAN_ERR_ACK: "no-ack",
    CAN_ERR_BUSOFF: "bus-off",
    CAN_ERR_BUSERROR: "bus-error",
    CAN_ERR_RESTARTED: "restarted",
    CAN_ERR_CNT: "counters",
}

# data[1]: the controller's status
CAN_ERR_CRTL_UNSPEC = 0x00
CAN_ERR_CRTL_RX_OVERFLOW = 0x01
CAN_ERR_CRTL_TX_OVERFLOW = 0x02
CAN_ERR_CRTL_RX_WARNING = 0x04
CAN_ERR_CRTL_TX_WARNING = 0x08
CAN_ERR_CRTL_RX_PASSIVE = 0x10
CAN_ERR_CRTL_TX_PASSIVE = 0x20
CAN_ERR_CRTL_ACTIVE = 0x40  # back to error active

# data[2]: the protocol error
CAN_ERR_PROT_UNSPEC = 0x00
CAN_ERR_PROT_BIT = 0x01
CAN_ERR_PROT_FORM = 0x02
CAN_ERR_PROT_STUFF = 0x04
CAN_ERR_PROT_BIT0 = 0x08
CAN_ERR_PROT_BIT1 = 0x10
CAN_ERR_PROT_OVERLOAD = 0x20
CAN_ERR_PROT_ACTIVE = 0x40
CAN_ERR_PROT_TX = 0x80      # found while transmitting

# data[3]: where (a few of them)
CAN_ERR_PROT_LOC_UNSPEC = 0x00
CAN_ERR_PROT_LOC_SOF = 0x03
CAN_ERR_PROT_LOC_RES1 = 0x0D   # reserved bit 1: a CAN FD frame's FDF bit (extended format)
CAN_ERR_PROT_LOC_RES0 = 0x09   # reserved bit 0: a CAN FD frame's FDF bit (base format)
CAN_ERR_PROT_LOC_DATA = 0x0A
CAN_ERR_PROT_LOC_CRC_SEQ = 0x08
CAN_ERR_PROT_LOC_ACK = 0x19
CAN_ERR_PROT_LOC_ACK_DEL = 0x1B

STATES = ("error-active", "error-warning", "error-passive", "bus-off")


def error_frame(classes: int, *, lostarb: int = 0, ctrl: int = 0, prot: int = 0,
                loc: int = 0, trx: int = 0, tec: int | None = None,
                rec: int | None = None) -> tuple[int, bytes]:
    """(can_id, data) of an error frame. With counters given, CAN_ERR_CNT is set and they
    are in data[6] and data[7] (at most 255 each)."""
    if tec is not None or rec is not None:
        classes |= CAN_ERR_CNT
    data = bytes((lostarb & 0xFF, ctrl & 0xFF, prot & 0xFF, loc & 0xFF, trx & 0xFF, 0,
                  min(tec or 0, 255), min(rec or 0, 255)))
    return CAN_ERR_FLAG | (classes & CAN_ERR_MASK), data


def class_names(can_id: int) -> list[str]:
    """The classes an error frame's identifier names, as words ("bus-off", ...)."""
    return [name for bit, name in CLASS_NAMES.items() if can_id & bit]


def counters(can_id: int, data: bytes) -> tuple[int, int] | None:
    """(tec, rec) an error frame carries, None when it carries none."""
    if not can_id & CAN_ERR_CNT or len(data) < 8:
        return None
    return data[6], data[7]


def trusted_counters(can_id: int, data: bytes) -> tuple[int, int] | None:
    """The counters an error frame carries, or None when it carries none or they contradict
    the frame itself. Some drivers set CAN_ERR_CNT and leave both counters at 0:
    kvaser_usb with a Leaf v3 does on Linux 7.0. A bus error always raises one of the
    counters; error passive needs 128, error warning 96, bus-off a transmit counter past
    255 (a byte holds 255, so anything from 128 is taken)."""
    got = counters(can_id, data)
    if got is None:
        return None
    tec, rec = got
    high = max(tec, rec)
    if can_id & CAN_ERR_BUSOFF:
        return got if tec >= 128 else None
    if not high and can_id & (CAN_ERR_BUSERROR | CAN_ERR_PROT | CAN_ERR_ACK):
        return None
    state = reported_state(can_id, data)
    if (state == "error-passive" and high < 128) or (state == "error-warning" and high < 96):
        return None
    return got


def counters_fit(state: str, tec: int | None, rec: int | None) -> bool:
    """Whether counters can be true in this bus state: error passive needs 128, error
    warning 96, bus-off a transmit counter of 128 at least. A Kvaser Leaf v3 (firmware
    3.38) reports 0 / 0 while error passive, through kvaser_usb and through CANlib alike."""
    if tec is None or rec is None:
        return True
    high = max(tec, rec)
    return not ((state == "error-passive" and high < 128)
                or (state == "error-warning" and high < 96)
                or (state == "bus-off" and tec < 128))


def reported_state(can_id: int, data: bytes) -> str | None:
    """The bus state an error frame reports the adapter is in now, None when it tells
    none (a bus error alone)."""
    if can_id & CAN_ERR_BUSOFF:
        return "bus-off"
    if can_id & CAN_ERR_RESTARTED:
        return "error-active"
    if can_id & CAN_ERR_CRTL and len(data) > 1:
        status = data[1]
        if status & (CAN_ERR_CRTL_RX_PASSIVE | CAN_ERR_CRTL_TX_PASSIVE):
            return "error-passive"
        if status & (CAN_ERR_CRTL_RX_WARNING | CAN_ERR_CRTL_TX_WARNING):
            return "error-warning"
        if status & CAN_ERR_CRTL_ACTIVE:
            return "error-active"
    return None


def state_of(tec: int, rec: int) -> str:
    """The fault confinement state ISO 11898-1 gives these error counters."""
    if tec > 255:
        return "bus-off"
    if tec >= 128 or rec >= 128:
        return "error-passive"
    if tec >= 96 or rec >= 96:
        return "error-warning"
    return "error-active"
