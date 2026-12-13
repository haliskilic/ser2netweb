"""Protocol session factory."""
from __future__ import annotations

from typing import Any, Callable, Optional

from .base import ProtocolSession
from .raw import RawSession
from .telnet import TelnetSession
from .rfc2217 import Rfc2217Session


def make_session(protocol: str, serial_instance, poll_interval: float = 1.0,
                 read_only: bool = False,
                 log: Optional[Callable[[str], None]] = None,
                 signature: str = "",
                 on_setting: Optional[Callable[[str, Any, Any, str], None]] = None,
                 ) -> ProtocolSession:
    """``log``: where a session reports what the client sent that it refused or ignored;
    ``signature``: RFC 2217's answer to a SIGNATURE request (blank: the default);
    ``on_setting``: RFC 2217, told each serial setting the client changes (name, value,
    what it was, why the port refused it or "")."""
    if protocol == "raw":
        return RawSession()
    if protocol == "telnet":
        return TelnetSession()
    if protocol == "rfc2217":
        return Rfc2217Session(serial_instance, poll_interval=poll_interval, read_only=read_only,
                              log=log, signature=signature, on_setting=on_setting)
    raise ValueError(f"Unknown protocol: {protocol!r}")


__all__ = ["ProtocolSession", "make_session"]
