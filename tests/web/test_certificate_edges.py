"""Certificates and PEM files that are out of the ordinary (web/certinfo.py, selfsigned.py,
tlsupload.py), in this process (no socket):

  * a certificate OpenSSL loads but the cryptography package can't decode in full (a name in
    another character set, an unsupported name type, a T61String CN or issuer): its validity
    is read, what can't be decoded is left out, the start-up log and Settings show it, an
    upload is taken; any other error of the decoder is a CertReadError;
  * an end date of 9999-12-31 is shown without the platform's gmtime();
  * generating a self-signed pair again never leaves a new key next to the old certificate:
    neither when openssl fails (its last line is in the error) nor when the certificate's
    file can't be replaced; two at a time don't share a temporary file;
  * PEM blocks are found in one pass, also in a file of BEGIN lines without an END.

Run: python3 tests/web/test_certificate_edges.py
"""
from __future__ import annotations

import base64
import datetime
import os
import re
import ssl
import sys
import tempfile
import threading
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._optional import need

from ser2netweb import certwatch, config, runtime
from ser2netweb.web import auth, certinfo, selfsigned, tlsupload

CSRF = "cert-csrf"
UTC = datetime.timezone.utc


def tlv(tag: int, body: bytes) -> bytes:
    assert len(body) < 128
    return bytes([tag, len(body)]) + body


def write(path: str, data: bytes) -> str:
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def make(folder: str, stem: str, san: bytes = b"", end=None, cn: str = "gateway",
         patch: tuple[bytes, bytes] | None = None) -> tuple[str, str]:
    """A self-signed pair (certificate, key); `san`: the DER of its subject alternative
    names; `patch`: bytes replaced in the certificate, which is then signed again."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID, ObjectIdentifier

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(UTC)
    b = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
         .public_key(key.public_key()).serial_number(77)
         .not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(end or now + datetime.timedelta(days=100, hours=1)))
    if san:
        b = b.add_extension(x509.UnrecognizedExtension(ObjectIdentifier("2.5.29.17"), san),
                            critical=False)
    der = b.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)
    if patch:   # (the signature isn't checked when a server loads its own certificate)
        assert der.count(patch[0]) and len(patch[0]) == len(patch[1]), patch
        der = der.replace(*patch)
    return (write(os.path.join(folder, stem + ".pem"), ssl.DER_cert_to_PEM_cert(der).encode()),
            write(os.path.join(folder, stem + ".key"), key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption())))


def loads(cert: str, key: str) -> bool:
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
    except ssl.SSLError:
        return False
    return True


# what OpenSSL takes and the cryptography package refuses: the DER of the names
NAMES = {"cp1254": tlv(0x30, tlv(0x82, b"\xfeube-gw.local") + tlv(0x82, b"localhost")),
         "x400": tlv(0x30, tlv(0xA3, tlv(0x30, b""))),
         "address": tlv(0x30, tlv(0x87, b"\x0a\x00\x00\x01\x02"))}


def odd_pairs(folder: str) -> dict[str, tuple[str, str]]:
    pairs = {name: make(folder, name, san) for name, san in NAMES.items()}
    # the CN (the subject's and the issuer's) as a T61String (0x14) in ISO-8859-9
    pairs["t61"] = make(folder, "t61", cn="Corlu-gw",
                        patch=(tlv(0x0C, b"Corlu-gw"), tlv(0x14, b"\xc7orlu-gw")))
    return pairs


def test_odd_names(folder: str) -> None:
    for what, (cert, key) in odd_pairs(folder).items():
        assert loads(cert, key), f"{what}: OpenSSL refuses the pair (nothing to test)"
        info = certinfo.read(cert)
        assert info.state() == "valid" and info.days_left() == 100, (what, info)
        assert info.self_signed and info.names == [] and info.sha256, (what, info)
        assert info.subject == ("" if what == "t61" else "gateway"), (what, info.subject)
        line = runtime.tls_certificate_note(cert)
        assert line.endswith(": 100 days left"), (what, line)
        assert ("(name not readable), self-signed" in line) == (what == "t61"), line
    cert = make(folder, "plain")[0]
    with mock.patch.object(certinfo, "_with_cryptography", side_effect=RuntimeError("odd")):
        try:
            certinfo.read(cert)
        except certinfo.CertReadError as e:
            assert e.code == "undecodable" and "RuntimeError: odd" in str(e), (e.code, e)
        else:
            raise AssertionError("certinfo.read: not refused")
        assert "can't be decoded (RuntimeError: odd)" in runtime.tls_certificate_note(cert)
        c = certwatch.read_all([certwatch.Certificate("admin", "", cert)])[0]
        assert c.info is None and "can't be decoded" in c.problem, c
    print("a certificate whose names can't be decoded: its validity counts, the start goes "
          "on; any other error is a CertReadError  OK")


def test_upload_and_settings(folder: str) -> None:
    pairs = odd_pairs(folder)
    users = [{"username": "admin", "password_hash": "scrypt:1024:8:1$00$00", "role": "admin",
              "pwd_version": 1}]
    for what in ("cp1254", "t61"):
        with App({"users": users}) as a:
            me = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                  + auth.issue_session(a.state.config.secret_key, 3600, "admin", 1)}
            config.set_data_dir(a.state.data_dir)
            try:
                parts = b"".join(
                    b'--b\r\nContent-Disposition: form-data; name="%s"%s\r\n\r\n%s\r\n' % part
                    for part in ((b"_csrf", b"", CSRF.encode()),
                                 (b"cert_file", b'; filename="c.pem"', read(pairs[what][0])),
                                 (b"key_file", b'; filename="k.pem"', read(pairs[what][1]))))
                st = a.call("POST", "/settings/tls/upload", raw_body=parts + b"--b--\r\n", headers={
                    **me, "Content-Type": "multipart/form-data; boundary=b"})[0]
                assert st in (200, 303), (what, st)
                assert a.state.config.admin_ui.tls_cert.startswith("tls/uploaded-"), what
                a.state.config.admin_ui.tls_cert = pairs[what][0]
                st, _h, body = a.call("GET", "/settings", headers=me)
                assert st == 200 and "100 days left" in body, (what, st)
                assert ("(name not readable)" in body) == (what == "t61"), what
                with mock.patch.object(certinfo, "_with_cryptography",
                                       side_effect=RuntimeError("odd")):
                    st, _h, body = a.call("GET", "/settings", headers=me)
                assert st == 200 and "details can’t be shown" in body, (what, st)
            finally:
                config.set_data_dir(None)
    print("Settings: such a certificate can be uploaded and is shown  OK")


def test_far_end_date(folder: str) -> None:
    end = datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    cert = make(folder, "forever", end=end)[0]

    def windows_gmtime(t=None):   # (as on Windows: nothing after the year 3000)
        if t is not None and t > 32536850399:
            raise OSError(22, "Invalid argument")
        return time.gmtime(t)

    fake = types.SimpleNamespace(time=time.time, strftime=time.strftime, gmtime=windows_gmtime)
    with mock.patch.object(certinfo, "time", fake):
        line = runtime.tls_certificate_note(cert)
    assert " to 9999-12-31 23:59 UTC: " in line, line
    print("a certificate without an end date (9999-12-31) is described  OK")


# ---------------------------------------------------------------- the self-signed pair
def test_failed_openssl_keeps_the_pair(folder: str) -> None:
    cert, key = os.path.join(folder, "own.pem"), os.path.join(folder, "own.key")
    selfsigned.generate(cert, key)
    before = read(cert), read(key)

    def openssl(args, **_kw):   # writes the key, then can't write the certificate
        write(args[args.index("-keyout") + 1], b"a new key")
        raise selfsigned.subprocess.CalledProcessError(1, args, stderr=b"x\nno room left\n")

    with mock.patch.object(selfsigned, "_with_cryptography", side_effect=ImportError), \
            mock.patch.object(selfsigned, "find_openssl", lambda: "openssl"), \
            mock.patch.object(selfsigned.subprocess, "run", openssl):
        try:
            selfsigned.generate(cert, key)
        except selfsigned.CertError as e:
            assert "no room left" in str(e), e
        else:
            raise AssertionError("a failed openssl made a certificate")
    assert (read(cert), read(key)) == before, "the pair in use changed"
    print("openssl fails: the pair in use stays, the error says why  OK")


def test_certificate_held_open(folder: str) -> None:
    folder = os.path.join(folder, "held")
    os.makedirs(folder)
    cert, key = os.path.join(folder, "c.pem"), os.path.join(folder, "k.pem")
    real = os.replace

    def held(src, dst):   # as on Windows while another program has the certificate open
        if dst == cert:
            raise PermissionError(13, "in use")
        return real(src, dst)

    def refused() -> None:
        with mock.patch.object(os, "replace", held), \
                mock.patch.object(config, "REPLACE_WAIT_S", 0.0):
            try:
                selfsigned.generate(cert, key)
            except PermissionError:
                return
        raise AssertionError("no error for a certificate that can't be replaced")

    refused()
    assert os.listdir(folder) == [], os.listdir(folder)   # no key alone either
    selfsigned.generate(cert, key)
    before = read(cert), read(key)
    refused()
    assert (read(cert), read(key)) == before and loads(cert, key), "the pair doesn't match"
    assert sorted(os.listdir(folder)) == ["c.pem", "k.pem"], os.listdir(folder)
    print("a certificate that can't be replaced: the old key is put back  OK")


# ---------------------------------------------------------------- PEM blocks
def test_pem_blocks() -> None:
    old = re.compile(rb"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", re.S)
    a = b"-----BEGIN A-----\nAAAA\n-----END A-----\n"
    key = b"-----BEGIN EC PRIVATE KEY-----\nQkI=\n-----END EC PRIVATE KEY-----"
    for data in (b"", b"text", a, a + key + a, b"-----BEGIN A-----" + a, a[:-10] + a,
                 b"-----BEGIN A-----x-----BEGIN B-----y-----END B-----z-----END A-----" + a,
                 b"-----END A-----" + a, a.rstrip() + a, b"-----BEGIN A-----END A-----" + key,
                 b"-----BEGIN A----------END A-----BEGIN B-----x-----END B-----",
                 b"-----BEGIN a-----x-----END a-----", b"--" + a + b"-----BEGIN A-----"):
        assert tlsupload._pem_blocks(data) == old.findall(data), data
    # 256 KB of BEGIN lines (all of one type, all of different ones) without an END: the old
    # pattern took a minute of processor time for the first
    for data in (b"-----BEGIN A-----\n" * 14000,
                 b"".join(b"-----BEGIN A%d-----\n" % i for i in range(12000))):
        start = time.process_time()
        assert tlsupload._pem_blocks(data) == []
        took = time.process_time() - start
        assert took < 5, f"{took:.1f} s of processor time for {len(data) // 1024} KB"
    print("PEM blocks: as before, in one pass however many BEGIN lines have no END  OK")


def test_public_key_of_odd_fields() -> None:
    few = tlv(0x30, tlv(0x30, tlv(0x02, b"\x01") * 3))
    pem = b"-----BEGIN CERTIFICATE-----\n" + base64.b64encode(few) + b"\n-----END CERTIFICATE-----"
    assert tlsupload.public_key(pem) is None and not tlsupload.same_issuer(pem)
    print("a certificate with too few fields has no public key  OK")


def test_two_at_a_time(folder: str) -> None:
    cert, key = os.path.join(folder, "two.pem"), os.path.join(folder, "two.key")
    seen: set[str] = set()
    both = threading.Barrier(2, timeout=60)
    real = selfsigned._swap_in

    def swap(cert_tmp, *rest):
        seen.add(cert_tmp)
        both.wait()   # both have written their files aside
        real(cert_tmp, *rest)

    errors: list[Exception] = []

    def run() -> None:
        try:
            selfsigned.generate(cert, key)
        except Exception as e:
            errors.append(e)

    with mock.patch.object(selfsigned, "_swap_in", swap):
        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(90)
    assert not errors and len(seen) == 2, (errors, seen)
    assert loads(cert, key), "the pair doesn't match"
    print("two requests at a time: each has files of its own  OK")


def main() -> None:
    test_pem_blocks()
    test_public_key_of_odd_fields()
    if need("cryptography", what="certificates made for the tests"):
        with tempfile.TemporaryDirectory() as folder:
            for test in (test_odd_names, test_upload_and_settings, test_far_end_date,
                         test_failed_openssl_keeps_the_pair, test_certificate_held_open,
                         test_two_at_a_time):
                test(folder)
    print("\nPASS: unusual certificates and PEM files")


if __name__ == "__main__":
    main()
