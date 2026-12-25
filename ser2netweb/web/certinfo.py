"""What a TLS certificate file says about itself - its subject, names and validity - for
Settings → Admin TLS and the start-up log, for a self-signed certificate and a CA-issued
one alike. Only reads the file, found as every TLS file of the configuration is
(engine/tls.py: a relative path is one in the data directory).

Read with the optional `cryptography` package when it is there (the standalone executables
and the Docker image have it), otherwise with the decoder in Python's ssl module.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import ipaddress
import ssl
import time

from ..config import data_path
from ..engine import tls

SOON_DAYS = 30            # a certificate that ends sooner than this is flagged
_MAX_BYTES = 1024 * 1024  # a certificate file larger than this is not read
_EPOCH = datetime.datetime(1970, 1, 1)


@dataclasses.dataclass
class CertInfo:
    subject: str              # its common name (CN), else the whole subject; "": not decodable
    # its subject alternative names (DNS names, IP addresses); [] when they can't be decoded
    names: list[str]
    not_before: float         # valid from (epoch seconds)
    not_after: float          # valid until
    self_signed: bool         # issued by itself
    # the SHA-256 of the certificate (DER), as a Fleet updates page shows it to confirm
    # (3.5.0; "" when it could not be read)
    sha256: str = ""

    def fingerprint(self) -> str:
        """The SHA-256 fingerprint as browsers show it: AB:CD:... ("" without one)."""
        return colon_hex(self.sha256)

    def state(self, now: float | None = None) -> str:
        """"not_yet_valid", "expired", "expiring" (within SOON_DAYS) or "valid"."""
        now = time.time() if now is None else now
        if now < self.not_before:
            return "not_yet_valid"
        if now > self.not_after:
            return "expired"
        return "expiring" if self.not_after - now < SOON_DAYS * 86400 else "valid"

    def days_left(self, now: float | None = None) -> int:
        """Whole days until it ends (0 on its last day; negative once it has ended)."""
        return int((self.not_after - (time.time() if now is None else now)) // 86400)

    def describe(self, now: float | None = None) -> str:
        """One line for the log: subject, validity in UTC and what that means now."""
        def day(t: float) -> str:
            # (not time.gmtime(): on Windows it refuses dates after the year 3000)
            return (_EPOCH + datetime.timedelta(seconds=t)).isoformat(" ")[:16]
        state, days = self.state(now), self.days_left(now)
        count = f"{days} day" if days == 1 else f"{days} days"
        what = {"not_yet_valid": "NOT YET VALID (this host's clock is behind its start?)",
                "expired": "EXPIRED", "expiring": f"ends in {count}",
                "valid": f"{count} left"}[state]
        kind = ", self-signed" if self.self_signed else ""
        return (f"{self.subject or '(name not readable)'}{kind}, valid {day(self.not_before)} to "
                f"{day(self.not_after)} UTC: {what}")


class CertReadError(Exception):
    """The file can't be read as a certificate. `code`: "unreadable" (str(self) says
    why), "not_pem" (no PEM certificate in it), "no_decoder" (neither cryptography nor
    the ssl module's decoder is available) or "undecodable" (there is a certificate, but its
    details can't be decoded; TLS may well work with it)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


def read(path: str) -> CertInfo:
    """The first certificate in the PEM file at *path* (a path from the configuration:
    config.data_path). Raises CertReadError. Blocking file I/O: call via
    asyncio.to_thread from the event loop."""
    path = data_path(path)
    try:
        with open(path, "rb") as fh:
            data = fh.read(_MAX_BYTES + 1)
    except OSError as e:
        raise CertReadError("unreadable", e.strerror or str(e)) from None
    if len(data) > _MAX_BYTES or b"-----BEGIN CERTIFICATE-----" not in data:
        raise CertReadError("not_pem")
    try:
        info = _with_cryptography(data)
    except ImportError:
        info = _with_ssl(path)
    except CertReadError:
        raise
    except Exception as e:   # what a decoder raises for an odd certificate is its own affair
        raise CertReadError("undecodable", _undecodable(e)) from None
    info.sha256 = pem_sha256(data)
    return info


def _undecodable(e: Exception) -> str:
    return f"its details can't be decoded ({type(e).__name__}: {str(e)[:200]})"


def colon_hex(digest: str) -> str:
    """A hex digest as AB:CD:EF:... ("" for "")."""
    text = digest.upper()
    return ":".join(text[i:i + 2] for i in range(0, len(text), 2))


def pem_sha256(data: bytes) -> str:
    """The SHA-256 (hex) of the first PEM certificate in `data` (its DER), "" when there
    is none that decodes."""
    begin, end = b"-----BEGIN CERTIFICATE-----", b"-----END CERTIFICATE-----"
    start = data.find(begin)
    stop = data.find(end, start)
    if start < 0 or stop < 0:
        return ""
    try:
        der = ssl.PEM_cert_to_DER_cert(data[start:stop + len(end)].decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return ""
    return hashlib.sha256(der).hexdigest()


def _utc(value: datetime.datetime) -> float:
    if value.tzinfo is None:          # cryptography before 42: naive UTC
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.timestamp()


def _with_cryptography(data: bytes) -> CertInfo:
    """The names are decoded one by one when they are asked for, and more strictly than
    OpenSSL does (a name in another character set or of an unusual type raises): what can't
    be decoded is left out, the validity still counts."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    try:
        cert = x509.load_pem_x509_certificate(data)
    except ValueError:
        raise CertReadError("not_pem") from None
    subject = ""
    names: list[str] = []
    with contextlib.suppress(Exception):
        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        subject = str(cn[0].value) if cn else cert.subject.rfc4514_string()
    with contextlib.suppress(Exception):   # (x509.ExtensionNotFound: it has none)
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = [*san.get_values_for_type(x509.DNSName),
                 *(str(ip) for ip in san.get_values_for_type(x509.IPAddress))]
    try:
        self_signed = cert.issuer == cert.subject
    except Exception:   # a name that can't be decoded: the same bytes?
        from . import tlsupload
        self_signed = tlsupload.same_issuer(data)
    return CertInfo(
        subject=subject, names=names,
        not_before=_utc(getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before),
        not_after=_utc(getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after),
        self_signed=self_signed)


def _with_ssl(path: str) -> CertInfo:
    """ssl's own certificate decoder (the one its tests use; CPython has it on every
    platform): a source install without cryptography still sees its certificate."""
    decode = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decode is None:
        raise CertReadError("no_decoder")
    try:
        d = decode(path)
        subject = [kv for rdn in d.get("subject", ()) for kv in rdn]
        issuer = [kv for rdn in d.get("issuer", ()) for kv in rdn]
        cn = [v for k, v in subject if k == "commonName"]
        names = [_ip(v) if k == "IP Address" else str(v) for k, v in d.get("subjectAltName", ())
                 if k in ("DNS", "IP Address")]
        return CertInfo(subject=cn[0] if cn else tls.subject(d),
                        names=names, not_before=float(ssl.cert_time_to_seconds(d["notBefore"])),
                        not_after=float(ssl.cert_time_to_seconds(d["notAfter"])),
                        self_signed=subject == issuer)
    except UnicodeDecodeError as e:   # a name that is not UTF-8
        raise CertReadError("undecodable", _undecodable(e)) from None
    except (ssl.SSLError, ValueError, KeyError, TypeError):
        raise CertReadError("not_pem") from None


def _ip(value: object) -> str:
    """An IP address as cryptography writes it ('::1', not '0:0:0:0:0:0:0:1')."""
    text = str(value).strip()
    with contextlib.suppress(ValueError):
        return str(ipaddress.ip_address(text))
    return text
