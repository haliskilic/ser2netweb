"""Frames to python-can's Message, for the format written through python-can (BLF; it is
read without python-can). python-can is optional: ``load()`` imports it, or says what to
install."""
from __future__ import annotations

from typing import Any

from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                     F_TX, Frame, plain_id, raw_dlc)
from ._base import CAN_ERR_DLC, FormatUnavailable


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

