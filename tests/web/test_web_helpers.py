"""The web UI's helpers, called directly (no server): what each does with input that is
not what it usually gets.

  * sessions and signed payloads: a token whose signature is right but whose payload is
    no JSON object is refused (never an exception); a revoked session counted once;
    expired revocations dropped; API token checks; host names; token scopes;
  * certificates: a PEM without a certificate or with broken base64, a certificate
    without subject alternative names, naive UTC times, names that are no address;
  * the self-signed certificate without cryptography: no openssl, an openssl that is not
    there or fails;
  * uploaded TLS files: the public key read from a certificate's DER (and broken DER),
    the message of a file that does not load, a write that fails leaves nothing behind;
  * OIDC: OAuth error answers, a discovery document that is no object, redirects, a
    token answer without an ID token, the clock hint without iat;
  * LDAP group lookups against a stand-in connection: an entry that is not there, a
    search that fails, no search base, nested groups that can't be read (the direct
    ones stay);
  * the routes' small helpers: durations, IPv4-mapped client addresses, the scopes of a
    token, the live table's cache, the mapping form's parsers; the metrics of the
    traffic history and the archive.

Run: python3 tests/web/test_web_helpers.py
"""
import asyncio
import base64
import datetime
import hashlib
import json
import os
import shutil
import ssl
import sys
import tempfile
import time
import types
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (the repo root on sys.path)
from tests._optional import need

from starlette.datastructures import FormData
from starlette.requests import Request

from ser2netweb.config import ConfigError
from ser2netweb.engine import tls
from ser2netweb.web import auth, certinfo, ldap_auth, oidc_auth, selfsigned, tlsupload
from ser2netweb.web.routes import common, forms, system


def _crypto(what: str) -> bool:
    return need("cryptography", what=what)


# ---------------------------------------------------------------- sessions
def test_signed_tokens() -> None:
    secret = "k" * 64
    garbage = auth._b64e(b"\xff\xfe not json")
    listed = auth._b64e(json.dumps([1, 2]).encode())
    for payload in (garbage, listed):
        token = f"{payload}.{auth._sign(secret, payload)}"
        assert auth.decode_session(secret, token) is None, payload
        signed = f"{payload}.{auth._sign(auth._payload_secret(secret), payload)}"
        assert auth.read_payload(secret, signed) is None, payload
    good = auth.issue_session(secret, 60, "ann", 3)
    assert auth.decode_session(secret, good)["u"] == "ann"
    # a revoked session: once, however often it is revoked; expired ones are dropped
    rev = auth.RevokedSessions()
    assert rev.add(secret, good) is None and rev.add(secret, good) is None
    assert rev._count == {"ann": 1}, rev._count
    old = auth.issue_session(secret, 1, "bob", 0)
    assert rev.add(secret, old) is None and rev._count.get("bob") == 1
    later = time.time() + 5
    with mock.patch.object(auth.time, "time", lambda: later):
        assert rev.add(secret, auth.issue_session(secret, 60, "cy", 0)) is None
        assert "bob" not in rev._count and rev._count == {"ann": 1, "cy": 1}, rev._count
    # API tokens
    tok = auth.new_api_token()
    assert auth.verify_token(tok, auth.hash_token(tok))
    assert not auth.verify_token(tok, auth.hash_token(tok + "x"))
    assert not auth.verify_token("", auth.hash_token("")) and not auth.verify_token(tok, "")
    # a Host header that opens a bracket and never closes it names no host
    assert auth._host_only("[fe80::1") == "" and not auth.is_own_host("[fe80::1")
    assert auth._host_only("[::1]:8080") == "::1" and auth.is_own_host("[::1]:8080")
    # token scopes: none for no token; no scope: the role decides
    assert auth.token_scopes(None) == () and not auth.has_scope(None, "history-read")
    assert auth.scope_allows("", "DELETE", "/api/v1/mappings/x")
    print("signed tokens: a right signature over no JSON object is refused; a session "
          "revoked twice counts once, expired ones go; API tokens; host names; scopes  OK")


# ---------------------------------------------------------------- certificates
def _cert_without_san(folder: str) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "plain-device")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(7)
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    path = os.path.join(folder, "plain.pem")
    with open(path, "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    return path


def test_certificate_info(folder: str) -> None:
    assert certinfo.pem_sha256(b"no certificate here") == ""
    for body in (b"AAA", b"\xffAAAA"):   # bad padding, no ASCII
        assert certinfo.pem_sha256(b"-----BEGIN CERTIFICATE-----\n" + body
                                   + b"\n-----END CERTIFICATE-----\n") == "", body
    naive = datetime.datetime(2026, 1, 2, 3, 4, 5)
    aware = naive.replace(tzinfo=datetime.timezone.utc)
    assert certinfo._utc(naive) == certinfo._utc(aware) == aware.timestamp()
    assert certinfo._ip("0:0:0:0:0:0:0:1") == "::1"
    assert certinfo._ip(" device.local ") == "device.local"
    if not _crypto("a certificate without subject alternative names"):
        return
    path = _cert_without_san(folder)
    info = certinfo.read(path)
    assert info.subject == "plain-device" and info.names == [] and info.self_signed, info
    with open(path, "rb") as fh:
        pem = fh.read()
    assert info.sha256 == hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode())).hexdigest()
    print("certificates: no PEM or broken base64 has no fingerprint; one without SAN names "
          "none; naive times are UTC; a name that is no address stays as it is  OK")


def test_selfsigned_without_cryptography(folder: str) -> None:
    cert, key = os.path.join(folder, "c.pem"), os.path.join(folder, "k.pem")

    def no_crypto(*_a, **_k):
        raise ImportError("cryptography")

    with mock.patch.object(selfsigned, "_with_cryptography", no_crypto):
        for found in (None, os.path.join(folder, "no-such-openssl")):
            with mock.patch.object(selfsigned, "find_openssl", lambda found=found: found):
                try:
                    selfsigned.generate(cert, key)
                except selfsigned.CertError as e:
                    assert "cryptography" in str(e) and "openssl" in str(e), e
                else:
                    raise AssertionError(f"generated without a way to ({found})")
        # an openssl that fails (here: Python, which has no "req" script)
        with mock.patch.object(selfsigned, "find_openssl", lambda: sys.executable):
            try:
                selfsigned.generate(cert, key)
            except selfsigned.CertError as e:
                assert str(e).startswith("openssl failed:"), e
            else:
                raise AssertionError("a failing openssl made a certificate")
    assert not os.path.exists(cert)
    print("self-signed without cryptography: no openssl, one that is not there, one that "
          "fails: CertError saying so  OK")


# ---------------------------------------------------------------- uploads
def _pem(der: bytes) -> bytes:
    return (b"-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(der)
            + b"-----END CERTIFICATE-----\n")


def test_upload_parsing(folder: str) -> None:
    for der in (b"\x30\x85\x01\x02\x03\x04\x05",      # a length in 5 bytes
                b"\x30\x82\xff\xff\x30\x00",          # runs past the end
                b"\x30\x03\x02\x01\x01",               # a certificate with no fields
                b"\x30"):                             # cut off
        assert tlsupload.public_key(_pem(der)) is None, der
    assert tlsupload.public_key(b"-----BEGIN CERTIFICATE-----\n!!\n"
                                b"-----END CERTIFICATE-----\n") is None
    assert tlsupload.public_key(b"no PEM at all") is None
    if _crypto("the public key of a real certificate"):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
        with open(_cert_without_san(folder), "rb") as fh:
            pem = fh.read()
        spki = x509.load_pem_x509_certificate(pem).public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        assert tlsupload.public_key(pem) == spki
    err = tls.TlsFileError("ca_unreadable", "x", detail="permission denied")
    assert tlsupload._problem(err) == ("The uploaded TLS files could not be loaded: "
                                       "permission denied")
    assert tlsupload._problem(tls.TlsFileError("odd", "x")) == \
        "The uploaded TLS files could not be loaded: odd"
    # a write that fails leaves no temporary file behind
    target = os.path.join(folder, "aside")
    os.makedirs(target)

    class Full:
        def __init__(self, fd, mode):
            os.close(fd)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, data):
            raise OSError(28, "No space left on device")

    with mock.patch.object(tlsupload.os, "fdopen", Full):
        try:
            tlsupload._write_aside(target, b"key material")
        except OSError as e:
            assert e.errno == 28
        else:
            raise AssertionError("no error for a full disk")
    assert os.listdir(target) == [], os.listdir(target)
    print("uploads: the public key from a certificate's DER (broken DER: none), the message "
          "of a file that does not load, a failed write leaves nothing  OK")


# ---------------------------------------------------------------- OIDC
def test_oidc_helpers() -> None:
    assert oidc_auth._error_text(b"<html>gateway</html>") == "'<html>gateway</html>'"
    assert oidc_auth._error_text(json.dumps({"error": "invalid_grant", "error_description":
                                             "code expired"}).encode()) == \
        "'invalid_grant' ('code expired')"
    assert oidc_auth._error_text(b'{"message": "no"}') == "'{\"message\": \"no\"}'"
    issuer = f"https://idp-{time.time_ns()}.example.test"
    try:
        oidc_auth.discover(issuer, fetch=lambda url: ["not", "an", "object"])
    except ValueError as e:
        assert "not a JSON object" in str(e)
    else:
        raise AssertionError("a discovery document that is a list was taken")
    assert issuer not in oidc_auth._DISCOVERY_CACHE
    handler = oidc_auth._SecureRedirects()
    req = urllib.request.Request("https://idp.example.test/start")
    nxt = handler.redirect_request(req, None, 302, "Found", {}, "https://idp.example.test/next")
    assert nxt is not None and nxt.full_url == "https://idp.example.test/next"
    try:
        handler.redirect_request(req, None, 302, "Found", {}, "http://idp.example.test/next")
    except oidc_auth.InsecureEndpoint:
        pass
    else:
        raise AssertionError("a redirect to http:// was followed")
    assert "time synchronisation" in oidc_auth._clock_hint({})
    assert "time synchronisation" in oidc_auth._clock_hint({"iat": True})
    if not need("authlib", what="OIDC: a token answer without an ID token"):
        return
    # a token answer without an ID token: refused, logged
    settings = types.SimpleNamespace(issuer=issuer + "-2", client_id="s2n",
                                     client_secret="secret", redirect_uri="")
    doc = {"issuer": settings.issuer, "token_endpoint": settings.issuer + "/token",
           "jwks_uri": settings.issuer + "/jwks"}
    log: list[str] = []
    got = oidc_auth.complete(settings, "https://s2n/cb", "code-1", "nonce-1", log.append,
                             fetch=lambda url: doc, post=lambda url, data: {"access_token": "a"})
    assert got is None and log == ["OIDC: token response had no id_token"], log
    print("OIDC: error answers, a discovery document that is no object, redirects only to "
          "https://, the clock hint, a token answer without an ID token  OK")


# ---------------------------------------------------------------- LDAP
class _Entry:
    def __init__(self, dn: str, **attrs) -> None:
        self.entry_dn = dn
        self._attrs = attrs

    def __getitem__(self, name):
        if name not in self._attrs:
            raise KeyError(name)
        return types.SimpleNamespace(values=self._attrs[name])


class _Conn:
    """An ldap3 connection stand-in: search(base, filter) answers from `answers`
    ({(base or "", first characters of the filter): [entries] | Exception})."""

    def __init__(self, answers: dict) -> None:
        self.answers, self.entries, self.result, self.searches = answers, [], {}, []

    def search(self, base, flt, **kw):
        self.searches.append((base, flt))
        for (b, f), out in self.answers.items():
            if b == base and flt.startswith(f):
                if isinstance(out, Exception):
                    raise out
                if isinstance(out, dict):   # an error answer
                    self.entries, self.result = [], out
                    return False
                self.entries, self.result = out, {"result": 0}
                return True
        self.entries, self.result = [], {"result": 0}
        return False


_LDAP3 = types.SimpleNamespace(BASE="BASE", LEVEL="LEVEL", NO_ATTRIBUTES="1.1")


def _lookup(conn, log, **settings):
    s = types.SimpleNamespace(**{"group_attr": "memberOf", "nested_groups": False,
                                 "user_search_base": "", **settings})
    return ldap_auth._GroupLookup(conn, s, "ann", log.append, _LDAP3, lambda v: v)


def test_ldap_group_lookups() -> None:
    log: list[str] = []
    dn = "uid=ann,ou=people,dc=corp,dc=local"
    groups = _lookup(_Conn({}), log).direct(dn)
    assert groups == [] and groups.lookup_failed and f"no entry {dn!r}" in log[-1], log
    groups = _lookup(_Conn({(dn, "(objectClass"): TimeoutError("timed out")}), log).direct(dn)
    assert groups.lookup_failed and "TimeoutError: timed out" in log[-1], log
    # a sign-in name user@domain without a search base and a server without a domain
    groups = _lookup(_Conn({}), log).direct("ann@corp.local")
    assert groups.lookup_failed and "no user search base is set and the server names no " \
        "defaultNamingContext" in log[-1], log
    # nested groups: no base / an error answer / a failure: the direct groups stay
    direct = ["cn=staff,dc=corp,dc=local"]
    entry = _Entry(dn, memberOf=direct)
    for answers, said in (
            ({(dn, "(objectClass"): [entry]}, "nested groups: no base to search them in"),
            ({(dn, "(objectClass"): [entry], ("dc=corp,dc=local", "(member:"):
              {"result": 50, "description": "insufficientAccessRights"}},
             "nested groups under 'dc=corp,dc=local'"),
            ({(dn, "(objectClass"): [entry], ("dc=corp,dc=local", "(member:"):
              ConnectionResetError("reset")}, "nested groups: ConnectionResetError: reset")):
        base = "" if "no base" in said else "dc=corp,dc=local"
        groups = _lookup(_Conn(answers), log, nested_groups=True,
                         user_search_base=base).direct(dn)
        assert list(groups) == direct and groups.lookup_failed and said in log[-1], (said, log)
    # a NetBIOS domain where the server names no configuration context
    look = _lookup(_Conn({}), log)
    assert look.netbios_domain("CORP") == ""
    assert ldap_auth._values(_Entry("x"), "memberOf") == []
    assert ldap_auth.group_name("CORP\\Domain Admins") == "Domain Admins"
    assert ldap_auth._split_dn("cn=trailing\\") is None
    print("LDAP lookups: an entry that is not there, a failing search, no base, nested "
          "groups that can't be read (direct ones kept), names of groups  OK")


# ---------------------------------------------------------------- routes' helpers
def _request(headers=(), client=("127.0.0.1", 50000), lang="en") -> Request:
    scope = {"type": "http", "method": "GET", "path": "/", "root_path": "", "query_string": b"",
             "headers": [(k.encode(), v.encode()) for k, v in headers], "client": client,
             "server": ("127.0.0.1", 8080), "scheme": "http", "state": {"lang": lang}}
    return Request(scope)


def test_route_helpers() -> None:
    for bad in ("soon", None, float("inf"), [1]):
        assert common.duration(bad) == "", bad
    assert common.duration(3725) == "1h 02m" and common.duration(65) == "1m 05s"
    assert common.since("yesterday") == "" and common.since(None) == ""
    assert common.client_ip(_request(client=("::ffff:10.1.2.3", 5))) == "10.1.2.3"
    assert common.client_ip(_request(client=("::ffff:abcd", 5))) == "::ffff:abcd"
    for scopes in ([], ["fleet-monitor", "root"]):
        try:
            asyncio.run(common.set_token_scopes(types.SimpleNamespace(), "id", scopes))
        except ConfigError as e:
            assert "A token with scopes keeps one or more" in str(e)
        else:
            raise AssertionError(f"scopes {scopes} taken")
    # the mapping form's parsers
    assert forms._username_problem("") == "Username is required."
    assert forms._content_rules_from_form(FormData([("opt_content_rules_shown", "many")]),
                                          strict=False) == []
    deep = "[" * 100000 + "]" * 100000
    assert forms._parse_modbus_points(deep, strict=False) == []
    try:
        forms._parse_modbus_points(deep, strict=True)
    except ValueError as e:
        # a parser that gives up on the depth: the JSON is refused as a whole; one that
        # reads it (newer Pythons' go as deep as the stack): its first point is no object
        assert ("must be a valid JSON array of objects" in str(e)
                or "point #1 is not an object" in str(e)), e
    else:
        raise AssertionError("JSON nested too deeply was taken")
    print("route helpers: durations of what is no number, IPv4-mapped addresses, a token "
          "left without scopes, the form's parsers (rows, JSON nested too deeply)  OK")


def test_live_table_cache() -> None:
    rendered: list = []

    class Template:
        def render(self, context):
            rendered.append(context["n"])
            return f"<table>{context['n']}</table>"

    templates = types.SimpleNamespace(context_processors=[], get_template=lambda name: Template())
    table = common.LiveTable(types.SimpleNamespace(templates=templates), "t.html", size=2)

    async def ask(n: int, sent: str = ""):
        headers = [("x-content-hash", sent)] if sent else []
        return await table.answer(_request(headers), lambda: ((n,), None), n=n)

    first = asyncio.run(ask(1))
    tag1 = first.headers["x-content-hash"]
    assert first.status_code == 200 and first.body == b"<table>1</table>"
    for n in (2, 3):
        asyncio.run(ask(n))
    assert len(table._bodies) == 2 and tag1 not in table._bodies, list(table._bodies)
    assert asyncio.run(ask(1, sent=tag1)).status_code == 204   # the browser has it
    again = asyncio.run(ask(1))
    assert again.body == b"<table>1</table>" and rendered == [1, 2, 3, 1], rendered
    asyncio.run(ask(3))
    assert rendered == [1, 2, 3, 1], "a table in the cache is not rendered again"
    print("live table: at most `size` rendered tables kept, the oldest dropped first and "
          "rendered again when asked for  OK")


def test_metrics_helpers() -> None:
    logged: list[str] = []

    class Broken:
        async def lines(self):
            raise OSError(5, "Input/output error")

    state = types.SimpleNamespace(history=Broken(), log=logged.append)
    assert asyncio.run(system.history_metrics(state)) == []
    assert "metrics: the traffic history's lines can't be read" in logged[-1], logged
    dest = types.SimpleNamespace(id="d1", name='Site "A"', protocol="sftp")
    status = {"state": "ok", "failures": 0, "files": 3, "bytes": 1024, "missed": 0,
              "last_ok": 1700000000.5, "unsent": {"m-b": 10, "m-a": 20}, "behind": ["m-b"]}
    state = types.SimpleNamespace(
        archive=types.SimpleNamespace(status=lambda did: status),
        config=types.SimpleNamespace(history=types.SimpleNamespace(
            archive=types.SimpleNamespace(destinations=[dest]))))
    lines = system.archive_metrics(state)
    lbl = 'destination="d1",name="Site \\"A\\"",protocol="sftp"'
    assert f"ser2net_archive_last_success_timestamp_seconds{{{lbl}}} 1700000000.500" in lines
    assert lines[-4:] == [f'ser2net_archive_unsent_bytes{{{lbl},line="m-a"}} 20',
                          f'ser2net_archive_behind{{{lbl},line="m-a"}} 0',
                          f'ser2net_archive_unsent_bytes{{{lbl},line="m-b"}} 10',
                          f'ser2net_archive_behind{{{lbl},line="m-b"}} 1'], lines
    print("metrics: a traffic history that can't be read leaves its lines out (logged); "
          "the archive's last success and what each line has not sent  OK")


def main() -> None:
    folder = tempfile.mkdtemp(prefix="s2n-webhelpers-")
    try:
        test_signed_tokens()
        test_certificate_info(folder)
        test_selfsigned_without_cryptography(folder)
        test_upload_parsing(folder)
        test_oidc_helpers()
        test_ldap_group_lookups()
        test_route_helpers()
        test_live_table_cache()
        test_metrics_helpers()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("\nPASS: the web UI's helpers with unusual input")


if __name__ == "__main__":
    main()
