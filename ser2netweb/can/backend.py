"""What the hub needs from a CAN adapter, whichever driver stands behind it.

A backend is used from the hub's own threads: recv() from the reader thread, send() from
the scheduler thread, the rest from the status thread; a backend allows those to run at
the same time. The asyncio loop never calls one."""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Protocol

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


@dataclass
class BusSettings:
    """The bit timing and the modes of an adapter. A number that is 0 is left to the
    adapter (the sample point and the jump width it would pick itself)."""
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
    # fd, listen-only, one-shot, berr-reporting, hw-timestamps, tx-flush, identify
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
