"""The kinds of archive destination end to end (ser2netweb/history/archive/protocols.py and
the manager's rounds), each against a server in this process (tests/_archive_servers.py,
asyncssh's own server for SFTP):

  * SFTP (asyncssh): the host key is shown for confirmation first (nothing is sent until
    it is confirmed), then files go up under a temporary name and are renamed; another
    host key than the confirmed one stops it (and says so); a password or a private key
    signs in; a wrong password says so;
  * FTPS: AUTH TLS, the data channel protected, the server's certificate checked against
    the destination's CA file (and refused without it); plain FTP only with "I trust this
    network";
  * WebDAV over HTTPS: MKCOL, PUT under a temporary name, MOVE without overwriting, basic
    authentication;
  * S3: PUT signed with SigV4 (the server recomputes the signature and the payload's
    SHA-256), no rename, a wrong secret key refused, path-style and virtual-hosted names;
  * SMB with smbprotocol's smbclient MOCKED (no SMB server here): register_session with
    encryption on (off only with "I trust this network"), the share and folder as UNC
    paths, a temporary name, rename;
  * every kind: the .sha256 next to each file, Test connection writes no file;
  * (#294) SFTP with asyncssh 2.25 on, a destination confirmed with the RSA key of a server
    that signs it only with ssh-rsa (SHA-1) but shows an Ed25519 key too: its round says
    the Ed25519 key waits to be confirmed (as a changed key, with why); confirmed, the
    files go. A host key confirmed, or another server or port named (the form keeps the
    confirmed key), while a round connects to the one before: what that server showed is
    not offered; another change (a name) leaves it offered.

Servers listen on 127.0.0.1 (run it in a network namespace locally, as the other socket
tests). Run: python3 tests/history/test_history_archive_protocols.py
"""
import asyncio
import ftplib
import hashlib
import io
import os
import random
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._optional import need

from tests import _archive_servers as srv

from ser2netweb.history.archive import manager as am
from ser2netweb.history.archive import protocols as P

MID = "a00000000001"
MKEY = f"m-{MID}"


def config():
    return {"instance_id": "4157000000000003", "admin_ui": {"node_name": "node-p"},
            "mappings": [{"id": MID, "name": "PLC", "enabled": False,
                          "serial": {"port": "/dev/ttyS-p"}, "network": {"port": 47301}}]}  # fixed port: never started (disabled)


def _traffic(a, n=40, seed=1):
    line = a.state.history.line(MKEY)
    rng = random.Random(seed)
    sid = line.open_session("raw", "10.0.0.5:5000", "ali", "operator")
    for i in range(n):
        line.to_device(sid, b"cmd%04d " % i + rng.randbytes(16))
        line.from_device(b"rep%04d " % i + rng.randbytes(16))
    line.close_session(sid, "client-closed")
    a.state.history.store(MKEY).flush().result(timeout=60)


def _add(a, **fields):
    data = {"name": fields.pop("name", "dest"), "format": "csv", "gzip": False,
            "template": "{node}/{line}/{line}_{seq}.{ext}", "lines": [MKEY], **fields}
    return a.loop.run_until_complete(a.state.archive.save_destination(data, user="admin"))


def _round(a, dest):
    return a.loop.run_until_complete(a.state.archive.round(dest.id))


def _sidecar_ok(data, side, name):
    first = side.decode().splitlines()[0]
    assert first == f"{hashlib.sha256(data).hexdigest()}  {name}", (first, name)
    assert f"# chain head: {MKEY} seq=" in side.decode()


def _files(root):
    return sorted(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
                  for d, _s, ns in os.walk(root) for n in ns)


def _pki(tmp):
    from tests._pki import TestCA
    ca = TestCA(tmp)
    cert, key = ca.issue(tmp, "server", ["127.0.0.1"])
    return ca, srv.server_context(cert, key)


# ---------------------------------------------------------------------------- SFTP
def test_sftp():
    if not need("asyncssh", what="SFTP destinations"):
        return
    import asyncssh

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return (username, password) == ("arch", "sftp-pass")

    with tempfile.TemporaryDirectory() as root, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        host_key = asyncssh.generate_private_key("ssh-ed25519")
        client_key = asyncssh.generate_private_key("ssh-ed25519")
        other_key = asyncssh.generate_private_key("ssh-ed25519")
        authorized = asyncssh.import_authorized_keys(
            client_key.export_public_key("openssh").decode())

        def sftp(chan):
            return asyncssh.SFTPServer(chan, chroot=root)

        server = a.loop.run_until_complete(asyncssh.create_server(
            Server, "127.0.0.1", 0, server_host_keys=[host_key],
            authorized_client_keys=authorized, sftp_factory=sftp))
        port = server.sockets[0].getsockname()[1]
        try:
            dest = _add(a, protocol="sftp", host="127.0.0.1", port=port, username="arch",
                        folder="up", credentials={"password": "sftp-pass"})
            arch = a.state.archive
            # Test connection: the host key to confirm (nothing written)
            got = a.loop.run_until_complete(arch.test(dest))
            fp = host_key.get_fingerprint("sha256")
            assert not got["ok"] and got["fingerprint"] == fp and not got["changed"], got
            assert got["host_key"].split()[0] == "ssh-ed25519"
            assert os.listdir(root) == [], "nothing written"
            # a round waits for the confirmation
            assert _round(a, dest) is False
            st = arch.status(dest.id)
            assert st["state"] == "host-key" and st["host_key"]["fingerprint"] == fp, st
            assert os.listdir(root) == []
            dest = a.loop.run_until_complete(arch.pin_host_key(dest.id, got["host_key"]))
            assert P.fingerprint(dest.host_key) == fp
            assert arch.status(dest.id)["state"] != "host-key", "confirmed: tried again"
            got = a.loop.run_until_complete(arch.test(dest))
            assert got["ok"] and "up is there" in got["detail"], got
            assert _round(a, dest) is True, arch.status(dest.id)
            files = _files(root)
            assert files == ["up/node-p/PLC/PLC_000001.csv", "up/node-p/PLC/PLC_000001.csv.sha256"], files
            data = open(os.path.join(root, files[0]), "rb").read()
            _sidecar_ok(data, open(os.path.join(root, files[1]), "rb").read(), "PLC_000001.csv")
            assert b"cmd0000" in data or b"636d6430303030" in data
            # a private key instead of the password
            _traffic(a, 10, seed=2)
            a.loop.run_until_complete(arch.save_destination(
                {"credentials": {"password": None,
                                 "ssh_key": client_key.export_private_key("openssh").decode()}},
                dest.id))
            assert _round(a, dest) is True, arch.status(dest.id)
            assert "up/node-p/PLC/PLC_000002.csv" in _files(root)
            # an OpenSSH key with a passphrase (bcrypt), loaded and used off the main loop
            if need("bcrypt", what="OpenSSH private keys with a passphrase"):
                threads, options = [], []
                real_connect = asyncssh.connect

                def spy(*args, **kw):
                    threads.append(threading.get_ident())
                    options.append(kw)
                    return real_connect(*args, **kw)

                _traffic(a, 10, seed=9)
                a.loop.run_until_complete(arch.save_destination({"credentials": {
                    "ssh_key": client_key.export_private_key(
                        "openssh", passphrase="key-pass-123").decode(),
                    "ssh_key_passphrase": "key-pass-123"}}, dest.id))
                asyncssh.connect = spy
                try:
                    assert _round(a, dest) is True, arch.status(dest.id)
                finally:
                    asyncssh.connect = real_connect
                assert threads and threading.get_ident() not in threads, \
                    "asyncssh runs in a thread of its own"
                kw = options[0]   # (no agent, no ssh config, no Kerberos, no X.509 trust)
                assert (kw["gss_auth"], kw["gss_kex"], kw["agent_path"], kw["config"],
                        kw["x509_trusted_certs"]) == (False, False, None, None, None), kw
                assert "up/node-p/PLC/PLC_000003.csv" in _files(root)
                a.loop.run_until_complete(arch.save_destination({"credentials": {
                    "ssh_key_passphrase": "not-the-pass"}}, dest.id))
                _traffic(a, 3, seed=10)
                assert _round(a, dest) is False
                assert "can't be decrypted" in arch.status(dest.id)["error"], \
                    arch.status(dest.id)["error"]
                a.loop.run_until_complete(arch.save_destination({"credentials": {
                    "ssh_key_passphrase": "key-pass-123"}}, dest.id))
            # another host key than the confirmed one: stopped, and said
            _traffic(a, 5, seed=3)
            server.close()
            a.loop.run_until_complete(server.wait_closed())
            server = a.loop.run_until_complete(asyncssh.create_server(
                Server, "127.0.0.1", port, server_host_keys=[other_key],
                authorized_client_keys=authorized, sftp_factory=sftp))
            assert _round(a, dest) is False
            st = arch.status(dest.id)
            assert st["state"] == "host-key" and st["host_key"]["changed"], st
            assert st["host_key"]["fingerprint"] == other_key.get_fingerprint("sha256")
            assert "another host key" in st["error"], st["error"]
            assert not [f for f in _files(root) if f.endswith("PLC_000005.csv")]
            # a wrong password
            a.loop.run_until_complete(arch.save_destination(
                {"credentials": {"ssh_key": None, "ssh_key_passphrase": None, "password": "wrong"},
                 "host_key": P.key_line(other_key)}, dest.id))
            assert _round(a, dest) is False
            assert "refused the user name, password or key" in arch.status(dest.id)["error"]
        finally:
            server.close()
            a.loop.run_until_complete(server.wait_closed())
            a.loop.run_until_complete(a.state.archive.close())
            a.loop.run_until_complete(a.state.history.close())
    print("SFTP: host key confirmed first, then temporary name + rename, .sha256; another "
          "key stops it; password, private key, OpenSSH key with a passphrase; asyncssh "
          "in a thread of its own  OK")


def test_sftp_rsa_pin_round():
    if not need("asyncssh", what="SFTP destinations"):
        return
    import asyncssh
    if tuple(int(p) for p in asyncssh.__version__.split(".")[:2]) < (2, 25):
        print(f"SKIP an ssh-rsa-only SFTP server's round: asyncssh {asyncssh.__version__} "
              "still signs with SHA-1 RSA by default (2.25 on doesn't)")
        return

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return (username, password) == ("arch", "sftp-pass")

    rsa = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
    ed = asyncssh.generate_private_key("ssh-ed25519")
    with tempfile.TemporaryDirectory() as root, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        server = a.loop.run_until_complete(asyncssh.create_server(
            Server, "127.0.0.1", 0, server_host_keys=[rsa, ed],
            server_host_key_algs=["ssh-rsa", "ssh-ed25519"],
            sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=root)))
        port = server.sockets[0].getsockname()[1]
        arch = a.state.archive
        try:
            dest = _add(a, protocol="sftp", host="127.0.0.1", port=port, username="arch",
                        folder="up", host_key=P.key_line(rsa),
                        credentials={"password": "sftp-pass"})
            assert _round(a, dest) is False
            st = arch.status(dest.id)
            assert st["state"] == "host-key" and st["host_key"]["changed"], st
            assert st["host_key"]["key"] == P.key_line(ed), st["host_key"]
            assert st["error"] == P.RSA_PIN_REFUSED.format(ed.get_fingerprint("sha256")), \
                st["error"]
            assert os.listdir(root) == [], "nothing sent"
            # (confirmed in the destination's form, as a changed key: the password again)
            dest = a.loop.run_until_complete(arch.save_destination(
                {"host_key": st["host_key"]["key"], "credentials": {"password": "sftp-pass"}},
                dest.id))
            assert _round(a, dest) is True, arch.status(dest.id)
            assert "up/node-p/PLC/PLC_000001.csv" in _files(root), _files(root)

            # a change while a round connects to the server as it was, then that server
            # shows another key: offered only when the destination still names that server
            # with that key (a confirmation made meanwhile is not undone)
            other = asyncssh.generate_private_key("ssh-ed25519")
            _traffic(a, 5, seed=4)

            class Racing:
                def __init__(self, change):
                    self.change = change

                async def connect(self):
                    if self.change:
                        await arch.save_destination(self.change, dest.id)
                    raise P.HostKeyChanged(P.key_line(other), other.get_fingerprint("sha256"),
                                           "the server showed another host key")

                async def close(self):
                    pass

            pw = {"credentials": {"password": "sftp-pass"}}
            for change, offered in (
                    (None, True), ({"name": "renamed"}, True),
                    ({"host_key": P.key_line(other), **pw}, False),
                    # (the form sends the confirmed key back with another port, where it is
                    # to be confirmed again)
                    ({"port": port + 1, "host_key": P.key_line(other), **pw}, False)):
                arch._open = lambda d, *_a, change=change, **_k: Racing(change)
                try:
                    assert _round(a, dest) is False
                finally:
                    del arch._open
                st = arch.status(dest.id)
                if offered:
                    assert st["state"] == "host-key" and st["host_key"]["changed"], (change, st)
                else:
                    assert st["state"] != "host-key" and st["host_key"] is None, (change, st)
                    assert st["next_try"] is None, "tried at the next check, as it is now"
                    assert arch.destination(dest.id).host_key == (
                        "" if "port" in change else P.key_line(other)), change
                dest = arch.destination(dest.id)
        finally:
            server.close()
            a.loop.run_until_complete(server.wait_closed())
            a.loop.run_until_complete(arch.close())
            a.loop.run_until_complete(a.state.history.close())
    print("SFTP (#294): an RSA key the server signs only with ssh-rsa: its Ed25519 key to "
          "confirm, then the files go; a key confirmed during a round is not undone  OK")


_SERVER = r"""
import asyncio, sys
import asyncssh
root, keyfile = sys.argv[1], sys.argv[2]

class Server(asyncssh.SSHServer):
    def begin_auth(self, username):
        return True
    def password_auth_supported(self):
        return True
    def validate_password(self, username, password):
        return password == "lag-pass"

async def main():
    key = asyncssh.import_private_key(open(keyfile).read())
    srv = await asyncssh.create_server(
        Server, "127.0.0.1", 0, server_host_keys=[key],
        sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=root.encode()))
    print(srv.sockets[0].getsockname()[1], flush=True)
    await asyncio.Event().wait()

asyncio.run(main())
"""


def test_sftp_off_the_loop():
    """H4: an SFTP upload keeps the main event loop free: its lag stays below 50 ms (p99)
    while a big file goes up (SER2NETWEB_ARCHIVE_LAG_MB, 64 MB by default; the server in
    a process of its own)."""
    if not need("asyncssh", what="SFTP destinations"):
        return
    import asyncssh

    from ser2netweb.config import ArchiveDestination

    mb = int(os.environ.get("SER2NETWEB_ARCHIVE_LAG_MB", "64"))
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.join(tmp, "root")
        os.mkdir(root)
        host_key = asyncssh.generate_private_key("ssh-ed25519")
        keyfile = os.path.join(tmp, "hk")
        with open(keyfile, "w") as fh:
            fh.write(host_key.export_private_key().decode())
        proc = subprocess.Popen([sys.executable, "-c", _SERVER, root, keyfile],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            port = int(proc.stdout.readline())
            big = os.path.join(tmp, "big.log")
            with open(big, "wb") as fh:
                for _ in range(mb):
                    fh.write(os.urandom(1024 * 1024))
            dest = ArchiveDestination(id="00000000000000b1", name="lag", protocol="sftp",
                                      host="127.0.0.1", port=port, username="u",
                                      host_key=P.key_line(host_key),
                                      credentials={"password": "lag-pass"})

            async def main():
                d = P.open_destination(dest)
                lags = []
                stop = asyncio.Event()

                async def ticker():
                    while not stop.is_set():
                        t = time.monotonic()
                        await asyncio.sleep(0.01)
                        lags.append(time.monotonic() - t - 0.01)

                tick = asyncio.create_task(ticker())
                await asyncio.sleep(0.05)
                t0 = time.monotonic()
                await d.connect()
                await d.put(big, "big.log")
                took = time.monotonic() - t0
                await d.close()
                stop.set()
                await tick
                return sorted(lags), took

            lags, took = asyncio.run(main())
            assert os.path.getsize(os.path.join(root, "big.log")) == mb * 1024 * 1024
            p99 = lags[int(len(lags) * 0.99) - 1] if lags else 0
            print(f"  ({mb} MB in {took:.1f} s; loop lag p50 {lags[len(lags) // 2] * 1000:.1f} "
                  f"ms, p99 {p99 * 1000:.1f} ms, max {lags[-1] * 1000:.1f} ms, "
                  f"{len(lags)} ticks)")
            assert p99 < 0.050, f"the main loop lagged {p99 * 1000:.0f} ms (p99)"
        finally:
            proc.kill()
            proc.wait(10)
    print("SFTP: the upload runs off the main loop (its lag p99 below 50 ms)  OK")


# ---------------------------------------------------------------------------- FTP / FTPS
def test_ftps_session_reuse():
    """vsftpd (require_ssl_reuse) and others refuse a data connection that doesn't resume the
    control connection's TLS session: the client resumes it on TLS 1.2 and 1.3."""
    if not need("cryptography", what="FTPS TLS session reuse (a test CA)"):
        return

    def upload(client, version) -> None:
        ctx = srv.server_context(cert, key)
        ctx.minimum_version = ctx.maximum_version = version
        server = srv.FtpServer(tmp, "arch", "pw", ctx)
        try:
            with client(context=P.tls_context(ca.path), timeout=20) as ftp:
                ftp.connect("127.0.0.1", server.port)
                ftp.login("arch", "pw")
                ftp.prot_p()
                for _ in range(2):
                    ftp.storbinary("STOR reuse.bin", io.BytesIO(b"x" * 70_000))
                assert "reuse.bin" in ftp.nlst(".")
        finally:
            server.close()

    with tempfile.TemporaryDirectory() as tmp:
        ca, _ctx = _pki(tmp)
        cert, key = os.path.join(tmp, "server.pem"), os.path.join(tmp, "server.key")
        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            upload(P._ReusingFTP_TLS, version)
            try:   # ftplib's own starts a new session: the test server sees the difference
                upload(ftplib.FTP_TLS, version)
            except (ftplib.Error, OSError):
                pass
            else:
                raise AssertionError(f"{version.name}: a data connection with a new TLS session "
                                     "was taken")
    print("FTPS: data connections resume the control connection's TLS session (1.2, 1.3)  OK")


def test_ca_file_is_the_anchor():
    """Every certificate in the CA file is trusted as it is, on every Python: the server's own
    one alone, and a CA whose server certificate has no authority key identifier."""
    if not need("cryptography", what="the CA file of FTPS, WebDAV and S3 destinations"):
        return
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def shakes(ca_file, cert, key) -> None:
        a_in, a_out, b_in, b_out = (ssl.MemoryBIO() for _ in range(4))
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, key)
        c = P.tls_context(ca_file).wrap_bio(a_in, a_out, server_hostname="127.0.0.1")
        s = server.wrap_bio(b_in, b_out, server_side=True)
        done = set()
        for _ in range(10):
            for name, side, out, to in (("c", c, a_out, b_in), ("s", s, b_out, a_in)):
                try:
                    side.do_handshake()
                    done.add(name)
                except ssl.SSLWantReadError:
                    pass
                to.write(out.read())
        assert done == {"c", "s"}, done

    with tempfile.TemporaryDirectory() as tmp:
        ca, _ctx = _pki(tmp)
        cert, key = os.path.join(tmp, "server.pem"), os.path.join(tmp, "server.key")
        shakes(ca.path, cert, key)
        shakes(cert, cert, key)
        k = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        plain = (x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(ca.name)
                 .public_key(k.public_key()).serial_number(x509.random_serial_number())
                 .not_valid_before(now - datetime.timedelta(hours=1))
                 .not_valid_after(now + datetime.timedelta(days=2))
                 .add_extension(x509.SubjectAlternativeName([x509.IPAddress(
                     ipaddress.ip_address("127.0.0.1"))]), critical=True)
                 .sign(ca.key, hashes.SHA256()))
        cert, key = os.path.join(tmp, "plain.pem"), os.path.join(tmp, "plain.key")
        with open(cert, "wb") as fh:
            fh.write(plain.public_bytes(serialization.Encoding.PEM))
        with open(key, "wb") as fh:
            fh.write(k.private_bytes(serialization.Encoding.PEM,
                                     serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
        shakes(ca.path, cert, key)
        other, _ctx = _pki(tempfile.mkdtemp(dir=tmp))
        try:
            shakes(other.path, cert, key)
        except ssl.SSLCertVerificationError:
            pass
        else:
            raise AssertionError("another CA's certificate was taken")
    print("the CA file: any certificate in it is an anchor, another CA's is refused  OK")


def test_ftps_and_ftp():
    tls_ok = need("cryptography", what="FTPS (a test CA)")
    with tempfile.TemporaryDirectory() as tmp, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        arch = a.state.archive
        if tls_ok:
            ca, ctx = _pki(tmp)
            root = os.path.join(tmp, "ftps")
            os.mkdir(root)
            server = srv.FtpServer(root, "arch", "ftp-pass", ctx)
            try:
                dest = _add(a, name="ftps", protocol="ftps", host="127.0.0.1",
                            port=server.port, username="arch", folder="in",
                            credentials={"password": "ftp-pass"})
                got = a.loop.run_until_complete(arch.test(dest))
                assert not got["ok"] and "not trusted" in got["detail"], got
                # (another CA file is another destination: the password typed again)
                try:
                    a.loop.run_until_complete(arch.save_destination({"ca_file": ca.path},
                                                                    dest.id))
                except Exception as e:
                    assert "type the password" in str(e), e
                else:
                    raise AssertionError("the stored password went to another destination")
                a.loop.run_until_complete(arch.save_destination(
                    {"ca_file": ca.path, "credentials": {"password": "ftp-pass"}}, dest.id))
                dest = arch.destination(dest.id)
                got = a.loop.run_until_complete(arch.test(dest))
                assert got["ok"] and "over TLS" in got["detail"], got
                assert not [c for c in server.requests if c[0] == "STOR"], "a test stores none"
                assert _round(a, dest) is True, arch.status(dest.id)
                files = _files(root)
                assert files == ["in/node-p/PLC/PLC_000001.csv",
                                 "in/node-p/PLC/PLC_000001.csv.sha256"], files
                cmds = [c for c in server.requests if c[0] in ("AUTH", "PROT", "STOR", "RNFR",
                                                              "RNTO")]
                assert cmds[0] == ("AUTH", "TLS") and ("PROT", "P") in cmds, cmds
                stor = [c[1] for c in cmds if c[0] == "STOR"]
                assert re.search(r"/\.PLC_000001\.csv\.[0-9a-f]{8}\.part$", stor[0]), stor
                assert ("RNTO", "in/node-p/PLC/PLC_000001.csv") in cmds, cmds
                assert all(c[1] == "***" for c in server.requests if c[0] == "PASS")
                data = open(os.path.join(root, files[0]), "rb").read()
                _sidecar_ok(data, open(os.path.join(root, files[1]), "rb").read(),
                            "PLC_000001.csv")
            finally:
                server.close()
        # plain FTP: only with "I trust this network"
        root = os.path.join(tmp, "ftp")
        os.mkdir(root)
        server = srv.FtpServer(root, "arch", "ftp-pass")
        try:
            try:
                _add(a, name="plain", protocol="ftp", host="127.0.0.1", port=server.port,
                     username="arch", credentials={"password": "ftp-pass"})
            except Exception as e:
                assert "trust this network" in str(e), e
            else:
                raise AssertionError("plain FTP without the tick")
            dest = _add(a, name="plain", protocol="ftp", host="127.0.0.1", port=server.port,
                        username="arch", plain_trusted=True,
                        credentials={"password": "ftp-pass"})
            assert _round(a, dest) is True, arch.status(dest.id)
            assert "node-p/PLC/PLC_000001.csv" in _files(root)
            bad = types.SimpleNamespace(**{**dest.__dict__, "credentials": {"password": "no"}})
            got = a.loop.run_until_complete(arch.test(bad))
            assert not got["ok"] and got["detail"] == "the server refused (FTP 530)", got
            assert "wrong password" not in got["detail"], "never the server's own words"
        finally:
            server.close()
        a.loop.run_until_complete(arch.close())
        a.loop.run_until_complete(a.state.history.close())
    print("FTPS: AUTH TLS, PROT P, the certificate checked (CA file), temporary name + "
          "rename; plain FTP only when trusted  OK")


# ---------------------------------------------------------------------------- WebDAV
def test_webdav():
    if not need("cryptography", what="WebDAV over HTTPS (a test CA)"):
        return
    with tempfile.TemporaryDirectory() as tmp, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        ca, ctx = _pki(tmp)
        root = os.path.join(tmp, "dav")
        os.mkdir(root)
        server = srv.WebDavServer(root, "arch", "dav-pass", ctx)
        arch = a.state.archive
        try:
            dest = _add(a, protocol="webdav", url=f"https://127.0.0.1:{server.port}/dav/files/arch/",
                        username="arch", folder="ser2netweb", ca_file=ca.path,
                        credentials={"password": "dav-pass"})
            got = a.loop.run_until_complete(arch.test(dest))
            assert got["ok"], got
            assert not [r for r in server.requests if r[0] == "PUT"], "a test writes no file"
            assert _round(a, dest) is True, arch.status(dest.id)
            files = _files(root)
            assert files == ["ser2netweb/node-p/PLC/PLC_000001.csv",
                             "ser2netweb/node-p/PLC/PLC_000001.csv.sha256"], files
            methods = [r[0] for r in server.requests]
            assert "MKCOL" in methods and "MOVE" in methods, methods
            puts = [r[1] for r in server.requests if r[0] == "PUT"]
            assert re.search(r"/\.PLC_000001\.csv\.[0-9a-f]{8}\.tmp$", puts[0]), puts
            data = open(os.path.join(root, files[0]), "rb").read()
            _sidecar_ok(data, open(os.path.join(root, files[1]), "rb").read(), "PLC_000001.csv")
            # MOVE never writes over a file: the name taken meanwhile is refused
            d = P.open_destination(dest)
            a.loop.run_until_complete(d.connect())
            try:
                a.loop.run_until_complete(d.put(b"x", "node-p/PLC/PLC_000001.csv"))
            except P.NameTaken:
                pass
            else:
                raise AssertionError("written over")
            a.loop.run_until_complete(d.close())
            assert open(os.path.join(root, files[0]), "rb").read() == data
            a.loop.run_until_complete(arch.save_destination(
                {"credentials": {"password": "wrong"}}, dest.id))
            got = a.loop.run_until_complete(arch.test(arch.destination(dest.id)))
            assert not got["ok"] and "401" in got["detail"], got
            # https only, unless trusted
            try:
                a.loop.run_until_complete(arch.save_destination(
                    {"url": f"http://127.0.0.1:{server.port}/dav/",
                     "credentials": {"password": "dav-pass"}}, dest.id))
            except Exception as e:
                assert "http://" in str(e), e
            else:
                raise AssertionError("http:// without the tick")
        finally:
            server.close()
            a.loop.run_until_complete(arch.close())
            a.loop.run_until_complete(a.state.history.close())
    print("WebDAV: MKCOL, PUT under a temporary name, MOVE without overwriting, basic "
          "authentication, the certificate checked  OK")


# ---------------------------------------------------------------------------- S3
def test_s3():
    tls_ok = need("cryptography", what="S3 over HTTPS (a test CA)")
    with tempfile.TemporaryDirectory() as tmp, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        ctx = ca = None
        if tls_ok:
            ca, ctx = _pki(tmp)
        server = srv.S3Server("archive-bucket", "AKIATEST", "s3-secret-key", ctx)
        arch = a.state.archive
        scheme = "https" if tls_ok else "http"
        try:
            dest = _add(a, protocol="s3", url=f"{scheme}://127.0.0.1:{server.port}",
                        bucket="archive-bucket", region="eu-central-1", folder="hist",
                        username="AKIATEST", ca_file=ca.path if ca else "",
                        plain_trusted=not tls_ok,
                        credentials={"secret_key": "s3-secret-key"})
            got = a.loop.run_until_complete(arch.test(dest))
            assert got["ok"], got
            assert _round(a, dest) is True, arch.status(dest.id)
            keys = sorted(server.objects)
            assert keys == ["hist/node-p/PLC/PLC_000001.csv",
                            "hist/node-p/PLC/PLC_000001.csv.sha256"], keys
            assert server.checked >= 4, "every request signed right (SigV4 checked)"
            puts = [r for r in server.requests if r[0] == "PUT"]
            assert not any(".part" in r[1] for r in puts), "no rename on S3"
            _sidecar_ok(server.objects[keys[0]], server.objects[keys[1]], "PLC_000001.csv")
            # never written over: every PUT is conditional (If-None-Match: *), also with a
            # key that may only write (its HEAD is 403, "not there")
            original = server.objects[keys[0]]
            server.head_forbidden = True
            d = P.open_destination(arch.destination(dest.id))
            a.loop.run_until_complete(d.connect())
            assert a.loop.run_until_complete(d.size("node-p/PLC/PLC_000001.csv")) is None
            try:
                a.loop.run_until_complete(d.put(b"other", "node-p/PLC/PLC_000001.csv"))
            except P.NameTaken:
                pass
            else:
                raise AssertionError("an object was written over")
            a.loop.run_until_complete(d.close())
            assert server.objects[keys[0]] == original
            a.loop.run_until_complete(arch.save_destination({"template": "{line}.{ext}"},
                                                            dest.id))
            for seed in (11, 12):
                _traffic(a, 3, seed=seed)
                assert _round(a, dest) is True, arch.status(dest.id)
            assert {"hist/PLC.csv", "hist/PLC-2.csv"} <= set(server.objects), sorted(
                server.objects)
            server.head_forbidden = False
            a.loop.run_until_complete(arch.save_destination(
                {"credentials": {"secret_key": "wrong"}}, dest.id))
            _traffic(a, 5, seed=4)
            assert _round(a, dest) is False
            assert "the secret key is wrong" in arch.status(dest.id)["error"]
        finally:
            server.close()
            a.loop.run_until_complete(arch.close())
            a.loop.run_until_complete(a.state.history.close())
    # the names of the two addressings
    d = types.SimpleNamespace(protocol="s3", url="https://s3.example.com:9000/", port=0,
                              bucket="b-1", folder="/pre/", s3_addressing="virtual",
                              plain_trusted=False, ca_file="", username="k",
                              region="", credentials={"secret_key": "s"})
    s3 = P.S3Destination(d)
    assert s3._target("a b/c.csv") == ("b-1.s3.example.com:9000", "/pre/a%20b/c.csv")
    d.s3_addressing = "path"
    assert s3._target("a b/c.csv") == ("s3.example.com:9000", "/b-1/pre/a%20b/c.csv")
    assert s3._target("", bucket=True) == ("s3.example.com:9000", "/b-1")
    print("S3: SigV4-signed PUT (signature and payload hash checked by the server), no "
          "rename, a wrong secret key refused, path-style and virtual-hosted names  OK")


# ---------------------------------------------------------------------------- SMB (mocked)
class FakeSmb:
    """smbprotocol's smbclient, MOCKED: UNC paths on a folder of this computer."""

    def __init__(self, root):
        self.root = root
        self.sessions, self.calls = [], []
        self.path = types.SimpleNamespace(exists=self.exists)

    def _local(self, unc):
        parts = [p for p in unc.split("\\") if p]
        assert parts[0] == "fileserver", unc
        return os.path.join(self.root, *parts[1:])

    def register_session(self, server, **kw):
        self.sessions.append((server, kw))

    def reset_connection_cache(self, connection_cache=None):
        self.calls.append(("reset",))

    def makedirs(self, unc, exist_ok=False, **kw):
        self.calls.append(("makedirs", unc))
        os.makedirs(self._local(unc), exist_ok=exist_ok)

    def exists(self, unc, **kw):
        return os.path.exists(self._local(unc))

    def stat(self, unc, **kw):
        return os.stat(self._local(unc))   # (FileNotFoundError when it is not there)

    def open_file(self, unc, mode="rb", **kw):
        self.calls.append(("open", unc, mode))
        return open(self._local(unc), mode)

    def rename(self, src, dst, **kw):
        self.calls.append(("rename", src, dst))
        if os.path.exists(self._local(dst)):
            raise OSError("exists")
        os.rename(self._local(src), self._local(dst))


def test_smb_mocked():
    with tempfile.TemporaryDirectory() as root, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        fake = FakeSmb(root)
        P.SmbDestination.client = fake
        real = am.unavailable, am.load_protocol
        am.unavailable = am.load_protocol = lambda protocol: None   # (smbprotocol: mocked)
        try:
            dest = _add(a, protocol="smb", host="fileserver", username="arch",
                        folder="share/ser2netweb", credentials={"password": "smb-pass"})
            assert _round(a, dest) is True, a.state.archive.status(dest.id)
            server, kw = fake.sessions[0]
            assert server == "fileserver" and kw["encrypt"] is True and kw["port"] == 445
            assert kw["username"] == "arch" and kw["password"] == "smb-pass"
            files = _files(root)
            assert files == ["share/ser2netweb/node-p/PLC/PLC_000001.csv",
                             "share/ser2netweb/node-p/PLC/PLC_000001.csv.sha256"], files
            opens = [c for c in fake.calls if c[0] == "open"]
            assert re.fullmatch(r"\\\\fileserver\\share\\ser2netweb\\node-p\\PLC\\"
                                r"\.PLC_000001\.csv\.[0-9a-f]{8}\.part", opens[0][1]) \
                and opens[0][2] == "wb", opens
            assert ("rename", opens[0][1], "\\\\fileserver\\share\\ser2netweb\\node-p"
                    "\\PLC\\PLC_000001.csv") in fake.calls, fake.calls
            data = open(os.path.join(root, files[0]), "rb").read()
            _sidecar_ok(data, open(os.path.join(root, files[1]), "rb").read(), "PLC_000001.csv")
            assert ("reset",) in fake.calls, "its connections closed after the round"
            # unencrypted only when the network is trusted
            a.loop.run_until_complete(a.state.archive.save_destination(
                {"plain_trusted": True, "credentials": {"password": "smb-pass"}}, dest.id))
            got = a.loop.run_until_complete(a.state.archive.test(
                a.state.archive.destination(dest.id)))
            assert got["ok"] and fake.sessions[-1][1]["encrypt"] is False, (got, fake.sessions)
            try:
                _add(a, name="noshare", protocol="smb", host="fileserver", folder="")
            except Exception as e:
                assert "share" in str(e)
            else:
                raise AssertionError("no share")
        finally:
            P.SmbDestination.client = None
            am.unavailable, am.load_protocol = real
            a.loop.run_until_complete(a.state.archive.close())
            a.loop.run_until_complete(a.state.history.close())
    print("SMB (smbclient MOCKED): encrypted session, UNC share/folder, temporary name + "
          "rename, .sha256  OK")


def test_missing_packages():
    """A kind whose package is missing: said, with the pip command; nothing tried."""
    real = P.PROTOCOLS["sftp"]
    P.PROTOCOLS["sftp"] = P.Protocol("sftp", "SFTP (SSH)", "s2n-no-such-dist", "s2n_no_such_mod",
                                     "sftp", 22)
    try:
        problem = P.unavailable("sftp")
        assert problem is not None and problem.missing and "s2n-no-such-dist" in str(problem)
        with App(config()) as a:
            dest = _add(a, protocol="sftp", host="h.example", credentials={"password": "x"})
            got = a.loop.run_until_complete(a.state.archive.test(dest))
            assert not got["ok"] and "not installed" in got["detail"], got
            assert a.loop.run_until_complete(a.state.archive.round(dest.id)) is False
            assert a.state.archive.status(dest.id)["state"] == "unavailable"
    finally:
        P.PROTOCOLS["sftp"] = real
    assert P.unavailable("folder") is None and P.unavailable("ftps") is None
    print("a kind whose package is missing: unavailable, with what installs it  OK")


def test_lost_answers_http():
    """N8: an S3 PUT stored whose answer was lost is sent once more by the client: the 412
    it gets is for its own object (x-amz-meta-sha256), not another name; a WebDAV MOVE
    likewise. One object, no "-2"; and a name taken leaves no temporary file (N17)."""
    tls_ok = need("cryptography", what="WebDAV over HTTPS (a test CA)")
    with tempfile.TemporaryDirectory() as tmp, App(config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        _traffic(a)
        s3 = srv.S3Server("archive-bucket", "AKIATEST", "s3-secret-key")
        s3.lose_puts = 1
        arch = a.state.archive
        try:
            dest = _add(a, name="s3", protocol="s3", url=f"http://127.0.0.1:{s3.port}",
                        plain_trusted=True, bucket="archive-bucket", username="AKIATEST",
                        folder="", credentials={"secret_key": "s3-secret-key"})
            assert _round(a, dest) is True, arch.status(dest.id)
            data = sorted(k for k in s3.objects if not k.endswith(".sha256"))
            assert data == ["node-p/PLC/PLC_000001.csv"], sorted(s3.objects)
            assert s3.lose_puts == 0 and data[0] + ".sha256" in s3.objects
            # a key that may only write can't tell: another name (a duplicate, not a gap)
            _traffic(a, 10, seed=2)
            s3.head_forbidden, s3.lose_puts = True, 1
            assert _round(a, dest) is True, arch.status(dest.id)
            assert len([k for k in s3.objects if not k.endswith(".sha256")]) == 3
        finally:
            s3.close()
        if tls_ok:
            ca, ctx = _pki(tmp)
            root = os.path.join(tmp, "dav")
            os.mkdir(root)
            dav = srv.WebDavServer(root, "arch", "dav-pass", ctx)
            dav.lose_moves = 1
            try:
                dest = _add(a, name="dav", protocol="webdav",
                            url=f"https://127.0.0.1:{dav.port}/dav/files/arch/",
                            username="arch", folder="w", ca_file=ca.path,
                            credentials={"password": "dav-pass"})
                assert _round(a, dest) is True, arch.status(dest.id)
                files = _files(root)
                assert len([f for f in files if f.endswith(".csv")]) == 1, files
                assert not [f for f in files if f.endswith(".part")], files
                # a name taken: NameTaken, our temporary file deleted again
                d = P.open_destination(dest)

                async def taken():
                    await d.connect()
                    try:
                        await d.put(b"x", files[0].split("/", 1)[1])
                    except P.NameTaken:
                        return True
                    finally:
                        await d.close()
                    return False
                assert a.loop.run_until_complete(taken())
                assert not [f for f in _files(root) if f.endswith(".part")], _files(root)
            finally:
                dav.close()
        a.loop.run_until_complete(arch.close())
        a.loop.run_until_complete(a.state.history.close())
    print("lost answers: an S3 PUT and a WebDAV MOVE sent again find their own file (one "
          "object, no -2); a write-only key: another name; no temporary file left  OK")


def test_failed_tests_close():
    """N6: a Test connection that fails (an SFTP host key to confirm, a wrong password, an
    SMB session refused) closes what it opened: no thread, event loop or socket stays."""
    import threading
    with App(config()) as a:
        arch = a.state.archive
        fake = FakeSmb(tempfile.gettempdir())

        def refused(server, **kw):
            fake.sessions.append((server, kw))
            raise OSError("STATUS_LOGON_FAILURE")

        fake.register_session = refused
        P.SmbDestination.client = fake
        real = am.load_protocol
        am.load_protocol = lambda protocol: None
        try:
            dest = _add(a, name="m", protocol="smb", host="fileserver", username="arch",
                        folder="share", credentials={"password": "wrong"})
            for _ in range(3):
                got = a.loop.run_until_complete(arch.test(dest))
                assert not got["ok"], got
            assert fake.calls.count(("reset",)) >= 3, fake.calls
            # every smbclient call carries the account (no session of the machine's own)
            kw = P.SmbDestination(dest)._kw()
            assert kw["username"] == "arch" and kw["password"] == "wrong" and kw["encrypt"]
        finally:
            P.SmbDestination.client = None
            am.load_protocol = real
        if need("asyncssh", what="SFTP destinations"):
            import asyncssh

            class Server(asyncssh.SSHServer):
                def begin_auth(self, username):
                    return True

                def password_auth_supported(self):
                    return True

                def validate_password(self, username, password):
                    return password == "right"

            host_key = asyncssh.generate_private_key("ssh-ed25519")
            server = a.loop.run_until_complete(asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[host_key]))
            port = server.sockets[0].getsockname()[1]

            def sftp_threads():
                return sum(1 for t in threading.enumerate() if t.name == "archive-sftp")

            try:
                before = sftp_threads()
                dest = _add(a, name="s", protocol="sftp", host="127.0.0.1", port=port,
                            username="u", credentials={"password": "wrong"})
                for _ in range(4):   # (the host key to confirm)
                    got = a.loop.run_until_complete(arch.test(dest))
                    assert got.get("fingerprint"), got
                dest = a.loop.run_until_complete(arch.save_destination(
                    {"host_key": P.key_line(host_key)}, dest.id))
                for _ in range(4):   # (a wrong password)
                    got = a.loop.run_until_complete(arch.test(dest))
                    assert not got["ok"] and not got.get("fingerprint"), got
                assert sftp_threads() == before, (sftp_threads(), before)
            finally:
                server.close()
        a.loop.run_until_complete(arch.close())
    print("failed tests close what they opened (SFTP threads, SMB connections); every SMB "
          "call carries the account  OK")


def test_smb_no_dfs():
    """N7: smbclient never follows a DFS referral (to whatever server it names) in this
    process: refused, so an SMB destination talks only to its own server."""
    if not need("smbclient", what="SMB destinations"):
        return
    import smbclient._io as smb_io
    import smbclient._pool as smb_pool
    P._no_dfs()
    for mod in (smb_pool, smb_io):
        fn = getattr(mod, "dfs_request", None)
        if fn is None:
            continue
        try:
            fn(None, "\\\\x\\y")
        except P.DfsRefused as e:
            assert "DFS" in str(e)
        else:
            raise AssertionError(f"{mod.__name__}.dfs_request still follows referrals")
    print("SMB: DFS referrals refused (one server per destination)  OK")


if __name__ == "__main__":
    test_missing_packages()
    test_lost_answers_http()
    test_failed_tests_close()
    test_smb_no_dfs()
    test_smb_mocked()
    test_s3()
    test_webdav()
    test_ca_file_is_the_anchor()
    test_ftps_session_reuse()
    test_ftps_and_ftp()
    test_sftp()
    test_sftp_rsa_pin_round()
    test_sftp_off_the_loop()
    print("\nPASS: archive destinations over SFTP, FTPS / FTP, WebDAV, S3 and SMB (mocked)")
