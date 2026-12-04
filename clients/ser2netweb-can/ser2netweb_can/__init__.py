"""ser2netweb-can: the developer-PC side of the CAN buses a ser2netweb server shares.

A client library (CanClient for asyncio, SyncCanClient for threads), the command
ser2netweb-can (buses, status, dump, send, pcap, set, lock, unlock, attach), a python-can
interface (interface="ser2netweb") and bridges to a local SocketCAN interface (Linux) or a
Kvaser virtual channel (CANlib). MIT licensed, so it can go into any test software; it
needs only the websockets package (python-can for the plugin and the Kvaser bridge)."""
from ._version import __version__
from .client import CanClient, ClockEstimate, PeriodicJob, SyncCanClient, connect
from .errors import (ApiError, AuthError, CanClientError, ConnectError, Disconnected, Forbidden,
                     NotFound, ProtocolMismatch, RequestRefused, TlsError)
from .frames import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_RAW_DLC,
                     F_RAW_DLC_SHIFT, F_TX, Event, Frame, Outgoing, TxResult, outgoing)
from .tls import TlsOptions

__all__ = [
    "__version__", "CanClient", "SyncCanClient", "ClockEstimate", "PeriodicJob", "connect",
    "CanClientError", "ConnectError", "TlsError", "ApiError", "AuthError", "Forbidden",
    "NotFound", "RequestRefused", "ProtocolMismatch", "Disconnected",
    "Frame", "Outgoing", "TxResult", "Event", "outgoing", "TlsOptions",
    "CAN_EFF_FLAG", "CAN_RTR_FLAG", "CAN_ERR_FLAG", "F_FD", "F_BRS", "F_ESI", "F_TX",
    "F_RAW_DLC", "F_RAW_DLC_SHIFT",
]
