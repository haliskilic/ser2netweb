"""Self-signed certificate for the admin UI (Settings → Generate self-signed certificate).

Made in-process with the `cryptography` package — bundled in the standalone
executables — so no external `openssl` program is needed (Windows has none, and
minimal Linux installs often lack it). A source install without cryptography
falls back to the openssl command if one is on PATH (by full path: find_openssl).

Its dates come from the system clock. The certificate is valid from a day before now
(clients whose clock is a little behind this host's accept it at once) for DAYS days in
all - not DAYS from now: a longer lifetime is refused by Apple's clients. The openssl
fallback can't back-date (only recent OpenSSL releases let `openssl req` set the start
date): its certificates start now.
"""
from __future__ import annotations

import contextlib
import datetime
import ipaddress
import os
import secrets
import socket
import subprocess
import threading
from collections.abc import Iterator

from ..config import remove_when_free, replace_when_free
from ..i18n import _

DAYS = 825  # the longest lifetime browsers accept for a TLS server certificate
BACKDATE = datetime.timedelta(days=1)   # valid from this long before it is made
_SWAP = threading.Lock()   # _swap_in
OPENSSL_TIMEOUT_S = 30.0   # the openssl command gets this long to make the pair


class CertError(RuntimeError):
    """Neither cryptography nor a working openssl command is available."""


def generate(cert_path: str, key_path: str, common_name: str = "ser2netweb", days: int = DAYS) -> str:
    """Write a self-signed RSA-2048 certificate and its unencrypted private key (PEM).

    Returns how it was made: "cryptography" or "openssl". Raises CertError when
    neither is available or openssl fails; OSError if the files can't be written."""
    try:
        return _with_cryptography(cert_path, key_path, common_name, days)
    except ImportError:
        pass
    missing = CertError(_("this needs the Python package cryptography (pip install "
                          "cryptography) or the openssl program"))
    openssl = find_openssl()
    if openssl is None:
        raise missing
    with _aside(key_path, 0o600) as key_tmp, _aside(cert_path, 0o644) as cert_tmp:
        try:
            subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-keyout", key_tmp, "-out", cert_tmp, "-days", str(days),
                            "-subj", f"/CN={common_name}"],
                           check=True, capture_output=True, timeout=OPENSSL_TIMEOUT_S)
        except FileNotFoundError:
            raise missing from None
        except (subprocess.SubprocessError, OSError) as e:
            said = (getattr(e, "stderr", None) or b"").decode("utf-8", "replace").split("\n")
            last = next((ln.strip() for ln in reversed(said) if ln.strip()), "")
            raise CertError(f"openssl failed: {e}{f' ({last[:200]})' if last else ''}") from e
        _swap_in(cert_tmp, cert_path, key_tmp, key_path)
    return "openssl"


def find_openssl() -> str | None:
    """The openssl program by full path, looked up in the absolute PATH entries only.
    Windows searches an unqualified program name in the current directory (and the
    program's own folder) before PATH, so an openssl.exe planted in the working
    directory would otherwise run; a relative PATH entry does the same anywhere."""
    name = "openssl.exe" if os.name == "nt" else "openssl"
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or not os.path.isabs(entry):
            continue
        path = os.path.join(entry, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _with_cryptography(cert_path: str, key_path: str, common_name: str, days: int) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    alt_names: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        x509.IPAddress(ipaddress.ip_address("::1")),
    ]
    host = socket.gethostname()
    if host and host != "localhost" and host.isascii():
        alt_names.insert(0, x509.DNSName(host))
    start = datetime.datetime.now(datetime.timezone.utc) - BACKDATE
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + datetime.timedelta(days=days))   # days in all, back-dating included
        .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True,
                                     content_commitment=False, data_encipherment=False,
                                     key_agreement=False, key_cert_sign=False, crl_sign=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    with (_aside(key_path, 0o600, key_pem) as key_tmp,
          _aside(cert_path, 0o644, cert.public_bytes(serialization.Encoding.PEM)) as cert_tmp):
        _swap_in(cert_tmp, cert_path, key_tmp, key_path)
    return "cryptography"


@contextlib.contextmanager
def _aside(path: str, mode: int, data: bytes = b"") -> Iterator[str]:
    """A new file of its own next to `path` (another request at the same time has another)
    with `data`: its path, to be renamed to `path`; removed when it was not."""
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        yield tmp
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def _swap_in(cert_tmp: str, cert_path: str, key_tmp: str, key_path: str) -> None:
    """Rename both files, made aside, to their names. When the certificate's can't be
    replaced (Windows: another program has it open), the old key is put back: a new key
    next to the old certificate is a pair TLS refuses to start with."""
    # (one at a time: two requests must not end with the key of one, the certificate of the other)
    with _SWAP:
        try:
            with open(key_path, "rb") as fh:
                old_key = fh.read()
        except FileNotFoundError:
            old_key = None
        with _aside(key_path, 0o600, old_key or b"") as kept:
            replace_when_free(key_tmp, key_path)
            try:
                replace_when_free(cert_tmp, cert_path)
            except OSError:
                if old_key is not None:
                    replace_when_free(kept, key_path)
                else:
                    remove_when_free(key_path)
                raise
