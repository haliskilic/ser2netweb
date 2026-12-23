"""What the hub needs from a CAN adapter, whichever driver stands behind it.

A backend is used from the hub's own threads: recv() from the reader thread, send() from
the scheduler thread, the rest from the status thread; a backend allows those to run at
the same time. The asyncio loop never calls one."""
from __future__ import annotations

import dataclasses
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Collection, NamedTuple, Optional, Protocol

if TYPE_CHECKING:
    from .config import CanBusConfig


class BackendError(Exception):
    """A backend's failure. Its text is an English sentence fit for the log and the page."""


class AdapterMissing(BackendError):
    """The adapter is not there right now: unplugged, lent out, or its driver is not loaded."""


class TxQueueFull(BackendError):
    """The adapter takes no more frames at the moment."""


class NotPermitted(BackendError):
    """This process may not do that (the adapter's settings need the helper or more rights)."""


class NotSupported(BackendError):
    """The adapter, its driver or this computer can't do that."""


# transmitter delay compensation (TDC) of the CAN FD data phase: "" leaves it to the driver
# (Linux turns it on by itself, in auto mode, where the data phase allows it), auto (the
# controller measures the delay, tdcv; without tdco the driver computes that: Linux puts the
# secondary sample point at the data sample point), manual (tdcv as given), off
TDC_MODES = ("", "auto", "manual", "off")
# the largest tdcv, tdco and tdcf when the adapter reports no limits of its own
TDC_MAX = 127
# the modes a driver test may want of the adapter besides the usual ones: (BusSettings'
# field, the name Linux, `ip link` and LinkInfo.caps give it); off means not asked for
TEST_MODES = (("fd_non_iso", "fd-non-iso"), ("cc_len8_dlc", "cc-len8-dlc"),
              ("loopback", "loopback"), ("presume_ack", "presume-ack"),
              ("triple_sampling", "triple-sampling"))
# the settings only a CAN FD bus has, with their value when not asked for
FD_ONLY: dict[str, Any] = {"fd_non_iso": False, "tdc_mode": "", "tdcv": 0, "tdco": 0,
                           "tdcf": 0}
# the driver-test modes and TDC, each not asked for (what an adapter without them runs)
NOT_ASKED: dict[str, Any] = {**{attr: False for attr, _mode in TEST_MODES}, **FD_ONLY}


@dataclass
class BusSettings:
    """The bit timing and the modes of an adapter. A number that is 0 is left to the
    adapter (the sample point and the jump width it would pick itself); a mode that is off
    (TEST_MODES, TDC) is not asked for."""
    bitrate: int = 500000
    sample_point: float = 0.0        # 0.5 .. 0.95
    sjw: int = 0
    fd: bool = False
    data_bitrate: int = 2000000
    data_sample_point: float = 0.0
    data_sjw: int = 0
    listen_only: bool = True         # never acknowledges a frame, never sends
    one_shot: bool = False           # a frame is tried once only
    restart_ms: int = 100            # leaves bus-off by itself after this long (0: by hand)
    berr_reporting: bool = True      # reports every bus error, not only the state changes
    # the segments themselves instead of a bit rate and sample point (for driver tests):
    # the time quantum in ns and the segments in quanta, all 0 when not used
    tq: int = 0
    prop_seg: int = 0
    phase_seg1: int = 0
    phase_seg2: int = 0
    data_tq: int = 0
    data_prop_seg: int = 0
    data_phase_seg1: int = 0
    data_phase_seg2: int = 0
    # modes for driver tests (TEST_MODES)
    fd_non_iso: bool = False         # CAN FD frames in the format before ISO 11898-1:2015
    cc_len8_dlc: bool = False        # a classic frame of 8 bytes may carry a DLC of 9..15
    loopback: bool = False           # its own frames come back to it, none go on the bus
    presume_ack: bool = False        # a missing acknowledgement is no error
    triple_sampling: bool = False    # three samples per bit (classic, low bit rates)
    # transmitter delay compensation of the CAN FD data phase (TDC_MODES); its values in
    # CAN clock periods ("minimum time quanta"), 0 when not given: tdcv the delay (manual
    # only), tdco the secondary sample point's offset (auto: 0 lets the driver compute
    # it), tdcf the filter window (with tdco only)
    tdc_mode: str = ""
    tdcv: int = 0
    tdco: int = 0
    tdcf: int = 0


def fd_consistent(s: BusSettings) -> BusSettings:
    """`s` with what only CAN FD has (FD_ONLY) back to not asked for when CAN FD is off."""
    return s if s.fd else dataclasses.replace(s, **FD_ONLY)


def unsupported(s: BusSettings, caps: Optional[Collection[str]],
                tdc: Optional[dict[str, Any]] = None) -> str:
    """Why an adapter can't run the test modes and the TDC `s` asks for ("" when it can),
    an English sentence. `caps`: the modes it has (LinkInfo.caps' names), None when it
    does not tell; `tdc`: the ranges it reports for the TDC values (tdcv_min, tdcv_max,
    tdco_min ... tdcf_max), None when it reports none (then 0 to TDC_MAX)."""
    if caps is not None:
        for attr, mode in TEST_MODES:
            if getattr(s, attr) and (attr != "fd_non_iso" or s.fd) and mode not in caps:
                return f"The adapter can't do {mode} mode."
    if not s.fd or s.tdc_mode not in ("auto", "manual"):
        return ""
    if caps is not None and f"tdc-{s.tdc_mode}" not in caps:
        return (f"The adapter can't do transmitter delay compensation in {s.tdc_mode} mode "
                f"(tdc-{s.tdc_mode}).")
    for name in ("tdcv", "tdco", "tdcf") if s.tdc_mode == "manual" else ("tdco", "tdcf"):
        value = getattr(s, name)
        if not value and (name == "tdcf" or (name == "tdco" and s.tdc_mode == "auto")):
            continue   # (not asked for; tdco in auto mode: the driver computes it)
        low = int((tdc or {}).get(f"{name}_min", 0))
        high = int((tdc or {}).get(f"{name}_max", TDC_MAX))
        if name == "tdcf" and tdc is not None and not high:
            return ("The adapter has no filter window for transmitter delay compensation "
                    "(tdcf).")
        if not low <= value <= high:
            return f"The adapter takes {name} {low} to {high}, not {value}."
    return ""


@dataclass
class LinkInfo:
    """What an adapter says about itself and the bus."""
    state: str = "unknown"  # error-active | error-warning | error-passive | bus-off | stopped | unknown
    up: bool = False
    tec: int | None = None           # transmit / receive error counters, None when not told
    rec: int | None = None
    settings: BusSettings | None = None  # what the adapter really runs
    clock: int | None = None
    restarts: int | None = None
    bus_errors: int | None = None
    arbitration_lost: int | None = None
    # fd, listen-only, one-shot, berr-reporting, hw-timestamps, tx-flush, identify; the
    # TEST_MODES' names; tdc-auto, tdc-manual (transmitter delay compensation)
    caps: frozenset[str] = frozenset()
    name: str = ""                   # "can0"
    hardware: str = ""               # "Kvaser Leaf v3, serial 12345, usb 1-2"
    detail: dict[str, Any] = field(default_factory=dict)


class RawRx(NamedTuple):
    """A frame as a backend hands it to the hub."""
    ts: int        # ns since the epoch
    hw: int        # ns on the adapter's clock, 0 when it gives none
    can_id: int
    flags: int
    length: int
    data: bytes
    own: bool      # the echo of a frame this backend object sent: its transmission completed
    dropped: int   # frames the layer below lost since the call before


class CanBackend(Protocol):
    # send() is confirmed by an `own` echo from recv(), in the order of the transmissions
    confirms_tx: bool

    def open(self) -> None: ...

    def close(self) -> None: ...

    def recv(self, timeout: float) -> list[RawRx]:
        """Waits up to `timeout` seconds; 0 to 256 frames."""
        ...

    def send(self, can_id: int, flags: int, length: int, data: bytes) -> None:
        """Hands one frame to the adapter without waiting. Raises TxQueueFull."""
        ...

    def link_info(self) -> LinkInfo: ...

    def apply(self, settings: BusSettings) -> None:
        """Sets the adapter up anew. Raises NotPermitted or NotSupported."""
        ...

    def flush_tx(self) -> None:
        """Drops what the adapter has not put on the wire yet."""
        ...

    def restart(self) -> None:
        """Leaves bus-off now."""
        ...

    # (3.12.0) A backend that knows how many frames its adapter's transmit queue holds has
    # `tx_capacity` (int; None or absent: not known): the scheduler's bursts stay below it.
    # A backend whose adapter can blink its LED (caps "identify") also has
    #     def identify(self, seconds: int) -> None
    # (raises NotPermitted / NotSupported / BackendError); CanHub.identify() looks for it.
    # A backend that may set its adapter up anew by itself (python-can opens a bus again
    # when another program lets go of a Kvaser channel's settings) has a `reset_guard`
    # attribute (None at first): the hub sets it to a function of the error code ("settings",
    # "restarted") that gives a context manager, and the backend resets inside it. Meanwhile
    # nothing is sent; afterwards what was inside the adapter has failed with that code.


def default_backend() -> str:
    """The backend "auto" stands for on this computer."""
    return "socketcan" if sys.platform.startswith("linux") else "pythoncan"


def make_backend(bus: CanBusConfig, log: Callable[[str], None]) -> CanBackend:
    """The backend of a CAN bus's adapter. Raises NotSupported when this computer has
    none for it (the text says what is missing)."""
    kind = bus.adapter.backend
    if kind == "auto":
        kind = default_backend()
    if kind == "sim":
        from .sim import SimBackend
        return SimBackend(bus, log)
    if kind == "socketcan":
        if not sys.platform.startswith("linux"):
            raise NotSupported("SocketCAN adapters are a Linux feature; on this computer "
                               "choose the python-can backend.")
        from .socketcan import SocketCanBackend
        return SocketCanBackend(bus, log)
    if kind == "pythoncan":
        from .pythoncan import PythonCanBackend
        return PythonCanBackend(bus, log)
    raise NotSupported(f"Unknown CAN backend {kind!r}.")
