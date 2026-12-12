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
  * every kind: the .sha256 next to each file, Test connection writes no file.

Servers listen on 127.0.0.1 (run it in a network namespace locally, as the other socket
tests). Run: python3 tests/test_history_archive_protocols.py
"""
import hashlib
import os
import random
import tempfile
import types

from _asgi import App
from _optional import need

import _archive_servers as srv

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
    from _pki import TestCA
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
            assert "up/node-p/PLC/PLC_000003.csv" not in _files(root)
            # a wrong password
            a.loop.run_until_complete(arch.save_destination(
                {"credentials": {"ssh_key": None, "password": "wrong"},
                 "host_key": P.key_line(other_key)}, dest.id))
            assert _round(a, dest) is False
            assert "refused the user name, password or key" in arch.status(dest.id)["error"]
        finally:
            server.close()
            a.loop.run_until_complete(server.wait_closed())
            a.loop.run_until_complete(a.state.archive.close())
            a.loop.run_until_complete(a.state.history.close())
    print("SFTP: host key confirmed first, then temporary name + rename, .sha256; another "
          "key stops it; password or private key  OK")


# ---------------------------------------------------------------------------- FTP / FTPS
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
                a.loop.run_until_complete(arch.save_destination({"ca_file": ca.path}, dest.id))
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
                assert stor[0].endswith("/.PLC_000001.csv.part"), stor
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
            assert not got["ok"] and "refused" in got["detail"], got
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
            assert puts[0].endswith("/.PLC_000001.csv.part"), puts
            data = open(os.path.join(root, files[0]), "rb").read()
            _sidecar_ok(data, open(os.path.join(root, files[1]), "rb").read(), "PLC_000001.csv")
            # MOVE never writes over a file: the name taken meanwhile is refused
            d = P.open_destination(dest)
            a.loop.run_until_complete(d.connect())
            try:
                a.loop.run_until_complete(d.put(b"x", "node-p/PLC/PLC_000001.csv"))
            except P.UploadError as e:
                assert "exists" in str(e)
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
                    {"url": f"http://127.0.0.1:{server.port}/dav/"}, dest.id))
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
        real = am.unavailable
        am.unavailable = lambda protocol: None   # (smbprotocol may be missing: it is mocked)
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
            assert opens[0][1] == ("\\\\fileserver\\share\\ser2netweb\\node-p\\PLC\\"
                                   ".PLC_000001.csv.part") and opens[0][2] == "wb", opens
            assert ("rename", opens[0][1], opens[0][1].replace(".PLC_000001.csv.part",
                                                               "PLC_000001.csv")) in fake.calls
            data = open(os.path.join(root, files[0]), "rb").read()
            _sidecar_ok(data, open(os.path.join(root, files[1]), "rb").read(), "PLC_000001.csv")
            assert ("reset",) in fake.calls, "its connections closed after the round"
            # unencrypted only when the network is trusted
            a.loop.run_until_complete(a.state.archive.save_destination(
                {"plain_trusted": True}, dest.id))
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
            am.unavailable = real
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


if __name__ == "__main__":
    test_missing_packages()
    test_smb_mocked()
    test_s3()
    test_webdav()
    test_ftps_and_ftp()
    test_sftp()
    print("\nPASS: archive destinations over SFTP, FTPS / FTP, WebDAV, S3 and SMB (mocked)")
