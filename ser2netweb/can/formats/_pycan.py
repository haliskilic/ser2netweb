"""Frames to and from python-can's Message, for the formats read and written through
python-can (BLF). python-can is optional: ``load()`` imports it, or says what to install."""
from __future__ import annotations

from typing import Any

from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                     F_TX, Frame, plain_id, raw_dlc)
from ._base import CAN_ERR_BUSERROR, CAN_ERR_DLC, FormatUnavailable, make_frame

# the error classes of linux/can/error.h (TX_TIMEOUT .. CNT): an error message whose id
# holds no other bits and that has 8 bytes is taken for a linux error frame
_ERR_CLASSES = 0x000003FF


def load(what: str = "This file format") -> Any:
    """The python-can module, or FormatUnavailable with what to install."""
    try:
        import can
    except ImportError as e:
        raise FormatUnavailable(f"{what} needs python-can, which is not installed "
                                f"(pip install python-can): {e}") from e
    return can


def to_message(can: Any, frame: Frame, channel: Any = None) -> Any:
    """python-can's Message for a frame (time stamps as float seconds: µs survive)."""
    cid = frame.can_id
    if cid & CAN_ERR_FLAG:
        return can.Message(timestamp=frame.ts / 1e9, arbitration_id=cid & CAN_EFF_MASK,
                           is_extended_id=False, is_error_frame=True, dlc=CAN_ERR_DLC,
                           data=frame.data, is_rx=not frame.flags & F_TX, channel=channel,
                           check=False)
    rtr = bool(cid & CAN_RTR_FLAG)
    return can.Message(timestamp=frame.ts / 1e9, arbitration_id=plain_id(cid),
                       is_extended_id=bool(cid & CAN_EFF_FLAG), is_remote_frame=rtr,
                       is_fd=bool(frame.flags & F_FD), bitrate_switch=bool(frame.flags & F_BRS),
                       error_state_indicator=bool(frame.flags & F_ESI),
                       is_rx=not frame.flags & F_TX, dlc=raw_dlc(frame.flags) or frame.length,
                       data=None if rtr else frame.data, channel=channel, check=False)


def from_message(msg: Any, seq: int) -> Frame:
    """The Frame of a python-can Message (its time stamp to the µs)."""
    ts = round(float(msg.timestamp or 0.0) * 1e6) * 1000
    data = bytes(msg.data or b"")
    tx = not bool(getattr(msg, "is_rx", True))
    if msg.is_error_frame:
        cls = int(msg.arbitration_id or 0)
        if cls and not cls & ~_ERR_CLASSES and len(data) == CAN_ERR_DLC:
            return make_frame(seq, ts, CAN_ERR_FLAG | cls, data=data, tx=tx)
        return make_frame(seq, ts, CAN_ERR_FLAG | CAN_ERR_BUSERROR, tx=tx)
    can_id = int(msg.arbitration_id) & (CAN_EFF_MASK if msg.is_extended_id else 0x7FF)
    if msg.is_extended_id:
        can_id |= CAN_EFF_FLAG
    dlc = int(msg.dlc or 0)
    if msg.is_remote_frame:
        length = dlc if dlc <= 8 else 8
        return make_frame(seq, ts, can_id | CAN_RTR_FLAG, tx=tx, length=length, dlc=dlc)
    fd = bool(msg.is_fd)
    return make_frame(seq, ts, can_id, fd=fd, brs=bool(msg.bitrate_switch),
                      esi=bool(msg.error_state_indicator), tx=tx, data=data,
                      dlc=dlc if not fd and dlc > 8 else 0)
