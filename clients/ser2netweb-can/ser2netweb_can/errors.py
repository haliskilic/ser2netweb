"""The exceptions of this package. Every message is an English sentence fit for a log."""
from __future__ import annotations


def printable(text: object) -> str:
    """Text of the server for a terminal or a log line: control characters are written out
    (\\x1b), so that they do nothing there."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in str(text))


class CanClientError(Exception):
    """Anything that went wrong talking to a ser2netweb server."""


class ConnectError(CanClientError):
    """The server could not be reached, or the connection broke."""


class TlsError(ConnectError):
    """The server's certificate was not the expected one."""


class ApiError(CanClientError):
    """The server answered with an error (HTTP status, its error code and text)."""

    def __init__(self, status: int, code: str = "", detail: str = "") -> None:
        self.status = status
        self.code = code
        self.detail = detail
        text = printable(detail or code or "error")
        super().__init__(f"the server answered {status}: {text}" if status else text)


class AuthError(ApiError):
    """401: no token, or the server does not know it (or it expired)."""


class Forbidden(ApiError):
    """403: the token's role may not do that."""


class NotFound(ApiError):
    """404: no such CAN bus (or a server without CAN buses)."""


class RequestRefused(CanClientError):
    """The server refused a request on the stream (a CONTROL reply with ok false)."""

    def __init__(self, op: str, code: str, detail: str = "") -> None:
        self.op = op
        self.code = code
        self.detail = detail
        super().__init__(printable(f"{op} refused: {code}" + (f" ({detail})" if detail else "")))


class ProtocolMismatch(CanClientError):
    """The server does not speak protocol version 1 of the CAN stream."""


class Disconnected(CanClientError):
    """The connection ended before the answer came."""
