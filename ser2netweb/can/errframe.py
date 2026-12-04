"""Error frames in the layout of linux/can/error.h, which every backend hands to the hub:
the error class in the identifier (with CAN_ERR_FLAG), the details in the 8 data bytes
(controller status in data[1], protocol error type and location in data[2] and data[3],
the transmit and receive error counters in data[6] and data[7] with CAN_ERR_CNT).

A backend that is not Linux builds them here from what its driver says."""
from __future__ import annotations

from .errors import counters_fit
from .frame import CAN_ERR_FLAG

# the error class: bits of the identifier
CAN_ERR_TX_TIMEOUT = 0x00000001   # transmission timed out (the driver says so)
CAN_ERR_LOSTARB = 0x00000002      # arbitration lost; the bit in data[0]
CAN_ERR_CRTL = 0x00000004         # controller problems; data[1]
CAN_ERR_PROT = 0x00000008         # protocol violation; type in data[2], location in data[3]
CAN_ERR_TRX = 0x00000010          # transceiver status; data[4]
CAN_ERR_ACK = 0x00000020          # no acknowledge for a transmission
CAN_ERR_BUSOFF = 0x00000040       # the controller went bus-off
CAN_ERR_BUSERROR = 0x00000080     # a bus error (there can be thousands a second)
CAN_ERR_RESTARTED = 0x00000100    # the controller left bus-off (restarted)
CAN_ERR_CNT = 0x00000200          # data[6] and data[7] hold the error counters
CAN_ERR_MASK = 0x1FFFFFFF

# data[1]: the controller's state
CAN_ERR_CRTL_UNSPEC = 0x00
CAN_ERR_CRTL_RX_OVERFLOW = 0x01
CAN_ERR_CRTL_TX_OVERFLOW = 0x02
CAN_ERR_CRTL_RX_WARNING = 0x04
CAN_ERR_CRTL_TX_WARNING = 0x08
CAN_ERR_CRTL_RX_PASSIVE = 0x10
CAN_ERR_CRTL_TX_PASSIVE = 0x20
CAN_ERR_CRTL_ACTIVE = 0x40

# data[2]: the type of a protocol error
CAN_ERR_PROT_UNSPEC = 0x00
CAN_ERR_PROT_BIT = 0x01
CAN_ERR_PROT_FORM = 0x02
CAN_ERR_PROT_STUFF = 0x04
CAN_ERR_PROT_BIT0 = 0x08          # could not send a dominant bit
CAN_ERR_PROT_BIT1 = 0x10          # could not send a recessive bit
CAN_ERR_PROT_OVERLOAD = 0x20
CAN_ERR_PROT_ACTIVE = 0x40
CAN_ERR_PROT_TX = 0x80            # the error happened while transmitting

# data[3]: where in the frame
CAN_ERR_PROT_LOC_UNSPEC = 0x00
CAN_ERR_PROT_LOC_CRC_SEQ = 0x08
CAN_ERR_PROT_LOC_ACK = 0x19

CAN_ERR_DLC = 8

# the counter levels of the states (ISO 11898-1)
WARNING_LEVEL = 96
PASSIVE_LEVEL = 128


def error_frame(classes: int, data: bytes | bytearray = b"") -> tuple[int, bytes]:
    """(can_id, data) of an error frame: CAN_ERR_FLAG with `classes`, data padded to 8."""
    return CAN_ERR_FLAG | (classes & CAN_ERR_MASK), bytes(data[:CAN_ERR_DLC]).ljust(CAN_ERR_DLC,
                                                                                     b"\0")


def with_counters(classes: int, data: bytearray, tec: int | None, rec: int | None) -> int:
    """Puts the error counters into data[6] and data[7] when both are known; returns the
    classes with CAN_ERR_CNT then."""
    if tec is None or rec is None:
        return classes
    data[6] = max(0, min(tec, 255))
    data[7] = max(0, min(rec, 255))
    return classes | CAN_ERR_CNT


def state_frame(old: str, new: str, tec: int | None = None,
                rec: int | None = None) -> tuple[int, bytes] | None:
    """The error frame Linux sends when a controller changes from state `old` to `new`
    (LinkInfo.state values), or None when there is nothing to tell. As Linux does, the
    warning and passive bits name the counter that got there (both when they are equal or
    unknown)."""
    if new == old or new not in ("error-active", "error-warning", "error-passive", "bus-off"):
        return None
    if not counters_fit(new, tec, rec):   # (a Leaf v3 says 0 / 0 while error passive)
        tec = rec = None
    data = bytearray(CAN_ERR_DLC)
    if new == "bus-off":
        classes = CAN_ERR_BUSOFF
    elif new == "error-active":
        classes = CAN_ERR_CRTL | (CAN_ERR_RESTARTED if old == "bus-off" else 0)
        data[1] = CAN_ERR_CRTL_ACTIVE
    else:
        classes = CAN_ERR_CRTL
        t, r = tec or 0, rec or 0
        tx_side = tec is None or rec is None or t >= r
        rx_side = tec is None or rec is None or r >= t
        if new == "error-warning":
            data[1] = (CAN_ERR_CRTL_TX_WARNING if tx_side else 0) | (
                CAN_ERR_CRTL_RX_WARNING if rx_side else 0)
        else:
            data[1] = (CAN_ERR_CRTL_TX_PASSIVE if tx_side else 0) | (
                CAN_ERR_CRTL_RX_PASSIVE if rx_side else 0)
    classes = with_counters(classes, data, tec, rec)
    return error_frame(classes, data)


def restarted_frame(tec: int | None = None, rec: int | None = None) -> tuple[int, bytes]:
    """The error frame of a controller that was restarted (left bus-off)."""
    data = bytearray(CAN_ERR_DLC)
    data[1] = CAN_ERR_CRTL_ACTIVE
    return error_frame(with_counters(CAN_ERR_RESTARTED | CAN_ERR_CRTL, data, tec, rec), data)


def is_bus_error(can_id: int) -> bool:
    """An error frame that tells of one bus error (what berr-reporting switches), not of a
    change of the controller's state, bus-off or a restart."""
    state_bits = CAN_ERR_CRTL | CAN_ERR_BUSOFF | CAN_ERR_RESTARTED | CAN_ERR_TX_TIMEOUT
    return bool(can_id & (CAN_ERR_BUSERROR | CAN_ERR_PROT | CAN_ERR_LOSTARB | CAN_ERR_ACK
                          | CAN_ERR_TRX)) and not can_id & state_bits
