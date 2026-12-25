"""TLS for the REST calls and the stream: the server's certificate is verified against the
system's trust store by default, or a CA file; or it is pinned by the SHA-256 fingerprint
of the certificate (the self-signed certificate of a lab computer), checked right after the
handshake, before the token is sent."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ssl
from dataclasses import dataclass
from typing import Optional

from .errors import TlsError


def parse_fingerprint(text: str) -> bytes:
    """The 32 bytes of a SHA-256 fingerprint written as hex, with or without colons and a
    "sha256:" / "SHA256 Fingerprint=" prefix (what openssl x509 -fingerprint -sha256
    prints)."""
    t = text.strip()
    for prefix in ("sha256 fingerprint=", "sha256:", "sha256="):
        if t.lower().startswith(prefix):
            t = t[len(prefix):]
    hexdigits = "".join(c for c in t if c not in ": -")
    try:
        digest = bytes.fromhex(hexdigits)
    except ValueError:
        digest = b""
    if len(digest) != 32:
        raise ValueError(f"not a SHA-256 fingerprint (64 hex digits): {text!r}")
    return digest


def format_fingerprint(digest: bytes) -> str:
    return ":".join(f"{b:02X}" for b in digest)


def fingerprint_of(der: bytes) -> bytes:
    return hashlib.sha256(der).digest()


def check_peer(der: Optional[bytes], pin: bytes) -> None:
    """Raises TlsError when the certificate (DER) is not the pinned one."""
    if not der:
        raise TlsError("the server sent no certificate to check the fingerprint against")
    got = fingerprint_of(der)
    if not hmac.compare_digest(got, pin):
        raise TlsError("the server's certificate has the SHA-256 fingerprint "
                       f"{format_fingerprint(got)}, not the expected {format_fingerprint(pin)}")


@dataclass(frozen=True)
class TlsOptions:
    """ca_file: trust this CA (PEM) instead of the system's; fingerprint: accept exactly the
    certificate with this SHA-256 fingerprint (the chain and the name are then not checked,
    unless ca_file is given too)."""
    ca_file: Optional[str] = None
    fingerprint: Optional[str] = None

    def pin(self) -> Optional[bytes]:
        return parse_fingerprint(self.fingerprint) if self.fingerprint else None

    def context(self) -> ssl.SSLContext:
        """ValueError for a CA file that is missing or none."""
        if self.fingerprint and not self.ca_file:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE  # the pin is checked after the handshake
            return ctx
        if not self.ca_file:
            return ssl.create_default_context()
        try:
            return ssl.create_default_context(cafile=self.ca_file)
        except OSError as e:     # (ssl.SSLError too)
            raise ValueError(f"the CA file {self.ca_file}: "
                             f"{e.strerror or e} (a PEM certificate is wanted)") from None


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """An HTTPS connection that checks the pinned fingerprint before anything is sent."""

    def __init__(self, host: str, port: Optional[int] = None, *, pin: Optional[bytes],
                 context: ssl.SSLContext, timeout: float = 10.0) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._pin = pin

    def connect(self) -> None:
        super().connect()
        if self._pin is not None:
            try:
                check_peer(self.sock.getpeercert(binary_form=True), self._pin)
            except TlsError:
                self.sock.close()
                raise
