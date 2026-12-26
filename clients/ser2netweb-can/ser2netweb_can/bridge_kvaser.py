"""The local side of `ser2netweb-can attach BUS --kvaser-virtual N` (Windows, also Linux with
Kvaser's linuxcan): channel N of a Kvaser *virtual* device, through python-can's kvaser
interface (CANlib). The channels of one virtual device form one virtual bus, so CanKing,
the CANlib tools and every program that opens the device's OTHER channel see the remote bus
as if a Kvaser adapter were plugged in, and what they send goes to the remote bus.

Needs the Kvaser driver with its virtual channels (an option of the driver set-up) and
python-can (pip install "ser2netweb-can[python-can]").

Everything Kvaser-specific goes through KvaserApi, so the bridge can be tested with
python-can's "virtual" interface in its place. What this relies on, to be checked on a
Windows computer with the Kvaser driver:
  * python-can's kvaser interface opens a virtual channel with accept_virtual=True;
  * with receive_own_messages False and two handles (python-can's default), the bridge's
    read handle does not get the frames its write handle sent (CANlib's local tx echo is
    off), so a frame from the server is not sent back;
  * frames written on channel N reach the device's other channels, and theirs reach N;
  * an error frame written with canMSG_ERROR_FRAME reaches the other channels as an error
    frame (without the Linux error class bits: CANlib error frames carry none);
  * the virtual channels pass frames whatever bit rate each one is opened with; the bridge
    opens N with the remote bus's bit rate and CAN FD setting all the same, so the tool on
    the other channel can use the same values;
  * the channel's capability bits tell a virtual channel (canCHANNEL_CAP_VIRTUAL) apart, so
    a physical adapter is refused (the remote bus would be bridged onto a real bus)."""
from __future__ import annotations

import ctypes
import logging
import threading
from typing import Any, Dict, List, Optional

from .bridge import BridgeError, LocalFrame
from .frames import (CAN_EFF_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, Frame)

log = logging.getLogger("ser2netweb_can")
canCHANNEL_CAP_VIRTUAL = 0x00010000        # canlib.h
canCHANNELDATA_CHANNEL_CAP = 1
canCHANNELDATA_DEVDESCR_ASCII = 26
canCHANNELDATA_CHAN_NO_ON_CARD = 6


def _python_can() -> Any:
    try:
        import can
    except ImportError:
        raise BridgeError("--kvaser-virtual needs python-can: pip install "
                          "\"ser2netweb-can[python-can]\"") from None
    return can


def kvaser_bus_kwargs(channel: int, settings: Dict[str, Any]) -> Dict[str, Any]:
    """python-can's arguments for channel `channel` with the remote bus's settings."""
    kwargs: Dict[str, Any] = {"interface": "kvaser", "channel": int(channel),
                              "accept_virtual": True, "receive_own_messages": False,
                              "single_handle": False,
                              "bitrate": int(settings.get("bitrate") or 500000)}
    if settings.get("fd"):
        kwargs["fd"] = True
        kwargs["data_bitrate"] = int(settings.get("data_bitrate") or kwargs["bitrate"])
    return kwargs


class KvaserApi:
    """The calls into CANlib (through python-can)."""

    def channel_info(self, channel: int) -> Dict[str, Any]:
        """{"name": ..., "virtual": True/False/None (unknown), "on_card": its number on its
        device, from 0} of a CANlib channel."""
        info: Dict[str, Any] = {"name": f"CANlib channel {channel}", "virtual": None}
        try:
            from can.interfaces.kvaser import canlib
            caps = ctypes.c_uint32(0)
            canlib.canGetChannelData(channel, canCHANNELDATA_CHANNEL_CAP, ctypes.byref(caps),
                                     ctypes.sizeof(caps))
            info["virtual"] = bool(caps.value & canCHANNEL_CAP_VIRTUAL)
            name = ctypes.create_string_buffer(80)
            canlib.canGetChannelData(channel, canCHANNELDATA_DEVDESCR_ASCII, ctypes.byref(name),
                                     ctypes.sizeof(name))
            number = ctypes.c_uint(0)
            canlib.canGetChannelData(channel, canCHANNELDATA_CHAN_NO_ON_CARD,
                                     ctypes.byref(number), ctypes.sizeof(number))
            info["on_card"] = int(number.value)
            info["name"] = (f"{name.value.decode('ascii', 'replace')}, channel "
                            f"{number.value + 1}")
        except Exception as e:  # CANlib missing, or no such channel
            raise BridgeError(f"CANlib channel {channel}: {e} (is the Kvaser driver installed, "
                              "with its virtual channels?)") from None
        return info

    def open(self, channel: int, settings: Dict[str, Any]) -> Any:
        can = _python_can()
        try:
            return can.Bus(**kvaser_bus_kwargs(channel, settings))
        except Exception as e:
            raise BridgeError(f"CANlib channel {channel} did not open: {e}") from None


class KvaserVirtualPort:
    """Channel N of a Kvaser virtual device as the local side of a bridge.

    The bridge reads on one thread and writes on another. When the bus's bit rate or CAN FD
    setting changes, the reading thread opens the channel again, between two reads: a
    channel closed under a read that waits on it fails that read (CANlib's handles are
    not to be closed from another thread), and the bridge would stop. Writes wait for the
    swap (the lock)."""

    kernel_stamps = False

    def __init__(self, channel: int, api: Optional[KvaserApi] = None) -> None:
        self.channel = int(channel)
        self.api = api or KvaserApi()
        self.name = f"Kvaser virtual channel {self.channel}"
        self.lost = 0        # (CANlib does not tell)
        self._bus: Any = None
        self._settings: Dict[str, Any] = {}     # what the open channel was opened with
        self._pending: Optional[Dict[str, Any]] = None   # open it again with these
        self._lock = threading.Lock()           # the channel object: writes, the swap
        self._can: Any = None

    def device(self) -> str:
        """The virtual device by its first channel: its channels are one bus."""
        number = self.api.channel_info(self.channel).get("on_card")
        return f"kvaser{self.channel - (number if isinstance(number, int) else 0)}"

    def open(self, settings: Dict[str, Any]) -> None:
        self._can = _python_can()
        info = self.api.channel_info(self.channel)
        if info.get("virtual") is False:
            raise BridgeError(f"CANlib channel {self.channel} is {info.get('name')}, not a "
                              "virtual channel: the remote bus would be bridged onto a real "
                              "bus. Pick a channel of the Kvaser virtual device")
        self.name = str(info.get("name") or self.name)
        self._bus = self.api.open(self.channel, settings)
        self._settings = dict(settings)

    def read(self, timeout: float) -> List[LocalFrame]:
        self._reopen_if_asked()
        bus = self._bus
        if bus is None:
            return []
        out: List[LocalFrame] = []
        msg = bus.recv(timeout)
        while msg is not None:
            if msg.is_rx and not msg.is_error_frame:
                out.append(self._local(msg))
            if len(out) >= 256:    # (before the next one is taken from the channel)
                break
            msg = bus.recv(0)
        return out

    def _local(self, msg: Any) -> LocalFrame:
        can_id = int(msg.arbitration_id) | (CAN_EFF_FLAG if msg.is_extended_id else 0)
        if msg.is_remote_frame:
            return LocalFrame(can_id | CAN_RTR_FLAG, 0, int(msg.dlc), b"",
                              int(msg.timestamp * 1e9))
        flags = (F_FD if msg.is_fd else 0) | (F_BRS if msg.bitrate_switch else 0)
        data = bytes(msg.data)
        return LocalFrame(can_id, flags, len(data), data, int(msg.timestamp * 1e9))

    def message(self, frame: Frame) -> Any:
        """The python-can Message a frame from the server is written as."""
        can = self._can or _python_can()
        if frame.error:
            return can.Message(arbitration_id=frame.id, is_extended_id=False,
                               is_error_frame=True, dlc=frame.length, data=frame.data,
                               channel=self.channel)
        return can.Message(arbitration_id=frame.id, is_extended_id=frame.extended,
                           is_remote_frame=frame.remote, dlc=frame.length,
                           data=b"" if frame.remote else frame.data, is_fd=frame.fd,
                           bitrate_switch=frame.brs,
                           error_state_indicator=bool(frame.flags & F_ESI),
                           channel=self.channel)

    def write(self, frame: Frame) -> bool:
        with self._lock:
            bus = self._bus
            if bus is None:
                return False
            if frame.fd and not self._settings.get("fd"):
                return False
            try:
                bus.send(self.message(frame))
                return True
            except Exception as e:  # can.CanError: the channel's transmit buffer is full
                log.debug("%s: %s", self.name, e)
                return False

    def reconfigure(self, settings: Dict[str, Any]) -> None:
        """The bus's settings changed (called on the writing thread): the reading thread
        opens the channel again with them before its next read, when the bit rate or CAN
        FD differ from what it was opened with."""
        keys = ("bitrate", "fd", "data_bitrate")
        with self._lock:
            if self._bus is None:
                return
            same = all(settings.get(k) == self._settings.get(k) for k in keys)
            self._pending = None if same else dict(settings)

    def _reopen_if_asked(self) -> None:
        with self._lock:
            settings, self._pending = self._pending, None
            if settings is None or self._bus is None:
                return
            log.warning("%s: the bus now runs %s bit/s%s; opening the channel again",
                        self.name, settings.get("bitrate"),
                        " CAN FD" if settings.get("fd") else "")
            old, self._bus = self._bus, None
            try:
                old.shutdown()
            except Exception:
                pass
            self._bus = self.api.open(self.channel, settings)
            self._settings = dict(settings)

    def close(self) -> None:
        with self._lock:
            bus, self._bus = self._bus, None
            self._pending = None
        if bus is not None:
            try:
                bus.shutdown()
            except Exception:
                pass
