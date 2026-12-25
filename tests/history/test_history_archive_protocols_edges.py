"""The edges of the archive destinations' protocols (ser2netweb/history/archive/protocols.py)
that tests/history/test_history_archive_protocols.py does not reach: each kind called
directly (no manager), against servers in this process that answer what a real one may
(tests/_archive_servers.py, and quirky ones below), and stand-ins where there is no server
(SMB).

Checked:
  * reason(): every kind of failure as one classified line, never the server's own text
    (TLS, timeouts, refused, closed, unknown host, FTP codes, HTTP, SSH / SFTP codes, no SSH
    host key type in common, SMB NT status, a local error with its file);
  * a package whose module name is no module's is unavailable; the copy loop's reader
    (readinto, tell, stopped);
  * folder: a temporary file behind a link that leads out is never removed; one that is
    gone is fine; a folder this account can't write; a rename without hard links (a
    share): taken or not; a UNC path without "authenticate as the service account"
    (Windows; simulated elsewhere);
  * FTP: plain FTP without the tick; an absolute folder; SIZE refused for other reasons;
    a server that refuses NLST too; a QUIT that fails still closes; discard removes this
    node's temporary file;
  * SMB (smbclient MOCKED): no share, no account, a stat that fails otherwise, a rename
    onto a taken name, discard; smbclient itself held to one server (no DFS hook: refused);
  * WebDAV over http:// (only with the tick): a long answer read to its end, a server
    that closes after each answer, one that drops the connection twice, a size it can't
    tell, HEAD / MKCOL / PUT / MOVE refused (507: out of space), a MOVE whose name was
    taken meanwhile;
  * S3: the bucket missing or the key refused at Test connection, an object's size, the
    SHA-256 it keeps, an error code it names, virtual-hosted addressing's host;
  * SFTP: a host key that can't be fetched (refused), a pinned key or a private key that
    can't be read, a folder it may not make, a stat refused, an upload refused or
    stopped, a name taken before / at the rename, a rename refused, discard; size() and
    put() connect by themselves; (#294, asyncssh 2.25 on) a server whose RSA host key
    signs only with ssh-rsa (SHA-1): no host key type in common, said as such when the
    key is fetched and when it connects; given an Ed25519 key too, the destination pinned
    to the RSA key is shown the new one to confirm (as a changed key, with why), one
    pinned to an Ed25519 / ECDSA key is told which type the server no longer shows; the
    same RSA key with rsa-sha2 signatures is fine;
  * open_destination of no known kind; fingerprint of no key.

Run: python3 tests/history/test_history_archive_protocols_edges.py
"""
import asyncio
import contextlib
import errno
import ftplib
import hashlib
import http.client
import os
import socket
import ssl
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need
from tests._server import free_port

from tests import _archive_servers as srv

from ser2netweb.history.archive import protocols as P

DEST_ID = "00000000000000c1"


def _dest(**kw):
    base = {"id": DEST_ID, "protocol": "folder", "host": "", "port": 0, "url": "", "folder": "",
            "username": "", "bucket": "", "region": "", "s3_addressing": "path",
            "host_key": "", "ca_file": "", "plain_trusted": False, "service_account": False,
            "credentials": {}}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _fails(coro_or_fn, exc=P.UploadError, word=""):
    """Run a coroutine (or call a function): the exception it raised, checked."""
    try:
        if asyncio.iscoroutine(coro_or_fn):
            asyncio.run(coro_or_fn)
        else:
            coro_or_fn()
    except exc as e:
        assert word in str(e), (word, str(e))
        return e
    raise AssertionError(f"no {exc.__name__} ({word})")


# ---------------------------------------------------------------------------- reason()
def test_reasons():
    def mod_error(module, name, base=Exception, **attrs):
        cls = type(name, (base,), {"__module__": module})
        e = cls("the server's own words")
        for k, v in attrs.items():
            setattr(e, k, v)
        return e

    tls = ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] the server's own words")
    tls.reason, tls.library = "WRONG_VERSION_NUMBER", "SSL"   # (as _ssl.c makes them)
    cases = [
        (P.UploadError("said as it is"), "said as it is"),
        (tls, "TLS failed (WRONG_VERSION_NUMBER)"),
        (socket.timeout("timed out"), "no answer in time"),
        (asyncio.TimeoutError(), "no answer in time"),
        (ConnectionRefusedError(), "connection refused"),
        (BrokenPipeError(), "the connection was closed"),
        (http.client.RemoteDisconnected("bye"), "the connection was closed"),
        (socket.gaierror(-2, "Name or service not known"), "unknown host"),
        (ftplib.error_perm("553 no such folder: the server's own words"),
         "the server refused (FTP 553)"),
        (ftplib.error_reply("weird"), "the server refused"),
        (http.client.BadStatusLine("garbage"), "not the answer of the protocol expected"),
        (EOFError(), "not the answer of the protocol expected"),
        (mod_error("asyncssh.misc", "PermissionDenied"),
         "the server refused the user name, password or key"),
        (mod_error("asyncssh.sftp", "SFTPNoSuchFile", code=2), "SFTP: no such file or folder"),
        (mod_error("asyncssh.sftp", "SFTPQuotaExceeded", code=15),
         "SFTP: the server's quota is exceeded"),
        (mod_error("asyncssh.sftp", "SFTPOddOne", code=99), "SFTP: error 99"),
        (mod_error("asyncssh.public_key", "KeyImportError"),
         "the private key can't be read (KeyImportError)"),
        (mod_error("asyncssh.misc", "ConnectionLost", code=11),
         "the SSH connection failed (ConnectionLost 11)"),
        (mod_error("asyncssh.misc", "ProtocolError"), "the SSH connection failed (ProtocolError)"),
        # (#294) asyncssh's own words when no host key type is in common: the server's RSA
        # key signed only with ssh-rsa (SHA-1); another type (ssh-dss), or none; a key
        # exchange that fails otherwise
        *((mod_error("asyncssh.misc", "KeyExchangeFailed", code=3,
                     args=("No matching host key algorithm found, sent ssh-ed25519,"
                           f"rsa-sha2-256 and received {got}",)), want)
          for got, want in (("ssh-rsa", P.NO_HOST_KEY_TYPE),
                            ("ssh-dss,ssh-rsa", P.NO_HOST_KEY_TYPE),
                            ("ssh-dss", P.NO_COMMON_HOST_KEY),
                            ("rsa-sha2-512,ssh-rsa", P.NO_COMMON_HOST_KEY),
                            ("<None>", P.NO_COMMON_HOST_KEY))),
        (mod_error("asyncssh.misc", "KeyExchangeFailed", code=3),
         "the SSH connection failed (KeyExchangeFailed 3)"),
        (mod_error("smbprotocol.exceptions", "SMBOSError", OSError, strerror="Access denied",
                   ntstatus=0xC0000022), "SMB: Access denied (0xC0000022)"),
        (mod_error("smbclient._os", "SMBOSError", OSError, strerror=None, ntstatus="x"),
         "SMB: failed"),
        (FileNotFoundError(errno.ENOENT, "No such file or directory", "/x/y"),
         "No such file or directory: /x/y"),
        (PermissionError(errno.EACCES, "Permission denied"), "Permission denied"),
        (OSError(), "OSError"),
        (RuntimeError("the server's own words"), "RuntimeError"),
    ]
    for e, want in cases:
        got = P.reason(e)
        assert got == want or (want in got and "own words" not in got), (e, got, want)
        assert "own words" not in got, (e, got)
    print("reason(): every kind of failure classified, never the server's own words  OK")


def test_sftp_sha1_rsa_server():
    """(#294) asyncssh 2.25 no longer takes SHA-1 RSA signatures (ssh-rsa) by default: a
    server with only an RSA host key that it signs only that way (OpenSSH before 7.2,
    Dropbear before 2020.79) has no host key type in common with the destination, and says
    so (not "the SSH connection failed (KeyExchangeFailed 3)"), at Test connection's first
    look at the key and with the key pinned. With a key confirmed:
      * an RSA one, its server signing it only with ssh-rsa but showing an Ed25519 key too
        (an old server given one): that key is offered to confirm, as a changed one, with
        why (else only deleting and adding the destination again would let it confirm
        another key); what the server offers is not authenticated, so a man in the middle
        of a modern server can say the same: the text says it as the server's offer, names
        the key's fingerprint and warns (confirm only a key that server was given); the
        server showing no RSA key at all: its other key offered, as any changed key; the
        look at the other key failing, or giving the confirmed key back: no host key type
        in common, as said before the look;
      * an Ed25519 or ECDSA one, the server showing another type only: which type it no
        longer shows, nothing offered;
      * the same RSA key signed with rsa-sha2 (OpenSSH 7.2 on): it connects."""
    if not need("asyncssh", what="SFTP destinations"):
        return
    import asyncssh
    if tuple(int(p) for p in asyncssh.__version__.split(".")[:2]) < (2, 25):
        print(f"SKIP an ssh-rsa-only SFTP server: asyncssh {asyncssh.__version__} still "
              "signs with SHA-1 RSA by default (2.25 on doesn't)")
        return

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return password == "sftp-pass"

    rsa = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
    rsa2 = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
    ed = asyncssh.generate_private_key("ssh-ed25519")
    ec = asyncssh.generate_private_key("ecdsa-sha2-nistp256")

    async def main():
        servers = {}

        async def serve(name, keys, algs=None):
            kw = {"server_host_key_algs": algs} if algs else {}
            servers[name] = await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=keys, sftp_factory=True, **kw)
            return servers[name].sockets[0].getsockname()[1]

        sha1 = await serve("sha1", [rsa], ["ssh-rsa"])
        modern = await serve("modern", [rsa])
        sha1_ed = await serve("sha1+ed", [rsa, ed], ["ssh-rsa", "ssh-ed25519"])
        ed_only = await serve("ed", [ed])
        # (in front of a modern server with the RSA key confirmed: another RSA key, offered
        # with ssh-rsa only, and an Ed25519 one)
        mitm = await serve("mitm", [rsa2, ed], ["ssh-rsa", "ssh-ed25519"])

        async def outcome(port, pin):
            d = P.SftpDestination(_dest(protocol="sftp", host="127.0.0.1", port=port,
                                        username="u", host_key=pin,
                                        credentials={"password": "sftp-pass"}), timeout=10)
            try:
                await d.connect()
                return "connected"
            except P.HostKeyUnknown as e:   # (HostKeyChanged too)
                return e
            except P.UploadError as e:
                assert type(e.__cause__).__name__ == "KeyExchangeFailed", repr(e.__cause__)
                return str(e)
            finally:
                with contextlib.suppress(Exception):
                    await d.close()

        def offered(got, key, text):
            assert isinstance(got, P.HostKeyChanged), got
            assert (got.key, got.fingerprint) == (P.key_line(key), key.get_fingerprint("sha256"))
            assert str(got) == text, str(got)

        try:
            # no key confirmed yet (Test connection's first look), and the RSA key confirmed
            for pin in ("", P.key_line(rsa)):
                assert await outcome(sha1, pin) == P.NO_HOST_KEY_TYPE, pin
            # an RSA key confirmed, the server given an Ed25519 key too: offered, with why
            fp = ed.get_fingerprint("sha256")
            offered(await outcome(sha1_ed, P.key_line(rsa)), ed, P.RSA_PIN_REFUSED.format(fp))
            # ... the same from a man in the middle: said as the server's offer, with the
            # key's fingerprint and the warning
            got = await outcome(mitm, P.key_line(rsa))
            offered(got, ed, P.RSA_PIN_REFUSED.format(fp))
            assert str(got).startswith("the server offers the confirmed RSA key only with "
                                       "SHA-1") and f"({fp})" in str(got), str(got)
            assert "confirm it only if that server was given this key" in str(got), str(got)
            # ... the server showing no RSA key any more: its key offered, as any changed one
            offered(await outcome(ed_only, P.key_line(rsa)), ed,
                    f"the server showed another host key ({fp}) than the one confirmed: if it "
                    "was changed on purpose, confirm the new one")
            # an ECDSA or Ed25519 key confirmed, the server showing another type only: said
            assert await outcome(ed_only, P.key_line(ec)) == \
                P.TYPE_GONE.format("ecdsa-sha2-nistp256")
            assert await outcome(sha1, P.key_line(ed)) == P.TYPE_GONE.format("ssh-ed25519")
            # the second look at the server's key fails, or gives the confirmed key back:
            # what the connection said
            real_get = asyncssh.get_server_host_key

            async def no_answer(*_a, **_k):
                raise asyncio.TimeoutError()

            async def same_key(*_a, **_k):
                return rsa

            for fake in (no_answer, same_key):
                asyncssh.get_server_host_key = fake
                try:
                    assert await outcome(sha1_ed, P.key_line(rsa)) == P.NO_HOST_KEY_TYPE, fake
                finally:
                    asyncssh.get_server_host_key = real_get
            # the same RSA key signed with rsa-sha2: fine
            assert await outcome(modern, P.key_line(rsa)) == "connected"
        finally:
            for srv_ in servers.values():
                srv_.close()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(srv_.wait_closed(), 10)
    asyncio.run(main())
    print(f"SFTP (asyncssh {asyncssh.__version__}): a server whose RSA host key signs only with "
          "ssh-rsa: no host key type in common, said; a confirmed RSA key: the server's "
          "Ed25519 key offered, with why; an Ed25519 / ECDSA key: the type no longer shown, "
          "nothing offered; rsa-sha2: connects  OK")


def test_small_parts():
    # a package whose module name is no module's (a relative name): unavailable, said
    P.PROTOCOLS["s2n-test"] = P.Protocol("s2n-test", "test", "s2n-rel-dist", ".s2n_rel", "x")
    try:
        problem = P.unavailable("s2n-test")
        assert problem is not None and "s2n-rel-dist" in str(problem), problem
    finally:
        P.PROTOCOLS.pop("s2n-test")
    # the copy loop's reader: readinto, tell, seek; stopped once cancel is set
    cancel = threading.Event()
    fh, size = P._source(b"abcdef", cancel)
    assert size == 6 and fh.readable() and fh.seekable()
    buf = bytearray(4)
    assert fh.readinto(buf) == 4 and bytes(buf) == b"abcd" and fh.tell() == 4
    fh.seek(1)
    assert fh.read(2) == b"bc"
    cancel.set()
    _fails(lambda: fh.read(1), word="stopped")
    fh.close()
    # what every destination has by default: no digest, a discard and close of nothing
    base = P.Destination(_dest())

    async def defaults():
        assert await base.digest("a.log") is None
        await base.discard("a.log")
        await base.close()
    asyncio.run(defaults())
    assert P.fingerprint("ssh-ed25519") == "" and P.fingerprint("ssh-ed25519 !!!") == ""
    assert P.fingerprint("") == "" and P.fingerprint(None) == ""
    _fails(lambda: P.open_destination(_dest(protocol="gopher")), word="no such kind")
    print("small parts: a module name that is none, the copy loop's reader, a destination's "
          "defaults, fingerprint of no key, no such kind  OK")


# ---------------------------------------------------------------------------- folder
def _symlink(target, link):
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        return False
    return True


def test_folder_edges():
    with tempfile.TemporaryDirectory() as tmp:
        base, outside = os.path.join(tmp, "base"), os.path.join(tmp, "outside")
        os.makedirs(base)
        os.makedirs(outside)
        d = P.FolderDestination(_dest(folder=base), salt="node-x")
        # a temporary file of this node behind a link that leads out: never removed
        if _symlink(outside, os.path.join(base, "a")):
            victim = os.path.join(outside, os.path.basename(P.temp_name("b.log",
                                                                        d.token("a/b.log"))))
            with open(victim, "wb") as fh:
                fh.write(b"not the archive's")
            asyncio.run(d.discard("a/b.log"))
            assert os.path.exists(victim), "removed through a link that leads out"
            _fails(lambda: d._remove(P.temp_name("a/b.log", d.token("a/b.log"))),
                   word="outside the destination's folder")
        else:
            print("SKIP: symbolic links: this account may not make them")
        # a temporary file that is gone already: fine
        d._remove(P.temp_name("c.log", "abcd1234"))
        # a rename where there are no hard links (a share, FAT): renamed when the name is
        # free, NameTaken when it is not
        with open(os.path.join(base, "t1.part"), "wb") as fh:
            fh.write(b"one")
        with open(os.path.join(base, "t2.part"), "wb") as fh:
            fh.write(b"two")
        with open(os.path.join(base, "taken.log"), "wb") as fh:
            fh.write(b"first")
        if sys.platform != "win32":
            _fails(lambda: d._rename("t1.part", "taken.log"), P.NameTaken, "is there already")
            real_link = os.link

            def no_links(src, dst, *a, **k):
                raise PermissionError(errno.EPERM, "Operation not permitted")

            os.link = no_links
            try:
                _fails(lambda: d._rename("t1.part", "taken.log"), P.NameTaken,
                       "is there already")
                d._rename("t1.part", "free.log")
            finally:
                os.link = real_link
            with open(os.path.join(base, "taken.log"), "rb") as fh:
                assert fh.read() == b"first", "never written over"
            with open(os.path.join(base, "free.log"), "rb") as fh:
                assert fh.read() == b"one"
            assert not os.path.exists(os.path.join(base, "t1.part"))
        # Windows' branch: os.rename, which never replaces a file there
        real_platform = sys.platform
        sys.platform = "win32"
        try:
            d._rename("t2.part", "renamed.log")
        finally:
            sys.platform = real_platform
        assert os.path.exists(os.path.join(base, "renamed.log"))
        if real_platform == "win32":
            with open(os.path.join(base, "t3.part"), "wb") as fh:
                fh.write(b"three")
            _fails(lambda: d._rename("t3.part", "taken.log"), P.NameTaken, "is there already")
        # a UNC path signs in as this computer's account: only with the tick (Windows;
        # the same rule checked here as Windows has it)
        unc = P.FolderDestination(_dest(folder="\\\\fileserver\\share\\arch"))
        sys.platform = "win32"
        try:
            _fails(unc._connect, word="authenticate as the service account")
            P.FolderDestination(_dest(folder="C:\\arch"))._connect()
            P.FolderDestination(_dest(folder="\\\\fileserver\\share\\arch",
                                      service_account=True))._connect()
        finally:
            sys.platform = real_platform
        # a folder this account can't write into: Test connection says so
        ro = os.path.join(tmp, "read-only")
        os.makedirs(ro)
        os.chmod(ro, 0o500)
        try:
            if os.name == "posix" and not os.access(ro, os.W_OK):
                got = _fails(P.FolderDestination(_dest(folder=ro)).check(),
                             word="can't write there")
                assert ro in str(got)
            else:
                print("SKIP: a folder this account can't write (root, or Windows)")
        finally:
            os.chmod(ro, 0o700)
    print("folder: a temporary file behind a link that leads out is never removed, one gone "
          "is fine; a rename without hard links; Windows' rename; a UNC path needs the "
          "tick; a folder that can't be written  OK")


# ---------------------------------------------------------------------------- FTP
class _QuirkyFtpHandler(srv._FtpHandler):
    def command(self, cmd, arg):
        owner = self.server.owner
        if self.logged_in and cmd == "SIZE" and owner.size_reply:
            self.send(owner.size_reply)
            return True
        if self.logged_in and cmd == "NLST" and owner.nlst_reply:
            self.send(owner.nlst_reply)
            return True
        if self.logged_in and cmd == "DELE":
            p = self.path(arg)
            if os.path.isfile(p):
                os.remove(p)
                self.send("250 deleted")
            else:
                self.send("550 no such file")
            return True
        return super().command(cmd, arg)


class QuirkyFtp(srv._Threaded):
    def __init__(self, root, user, password):
        self.root, self.user, self.password, self.tls = root, user, password, None
        self.requests = []
        self.size_reply = self.nlst_reply = ""
        self.server = srv._FtpTcp(("127.0.0.1", 0), _QuirkyFtpHandler)
        self.server.owner = self
        self._serve()


def test_ftp_edges():
    _fails(lambda: P.FtpDestination(_dest(protocol="ftp", host="127.0.0.1"))._connect(),
           word="I trust this network")
    with tempfile.TemporaryDirectory() as root:
        ftp = QuirkyFtp(root, "arch", "ftp-pass")
        try:
            dest = _dest(protocol="ftp", host="127.0.0.1", port=ftp.port, username="arch",
                         folder="/up/in", plain_trusted=True,
                         credentials={"password": "ftp-pass"})
            d = P.FtpDestination(dest, timeout=10, salt="node-f")

            async def main():
                await d.connect()
                await d.put(b"hello", "x/a.log")   # (an absolute folder: made part by part)
                assert await d.size("x/a.log") == 5
                assert await d.size("x/none.log") is None
                # SIZE refused for another reason than "no such file": an error, said
                ftp.size_reply = "500 SIZE not understood"
                try:
                    await d.size("x/a.log")
                except P.UploadError as e:
                    assert str(e) == "the server refused (FTP 500)", e
                else:
                    raise AssertionError("SIZE 500 passed")
                # SIZE 550 and NLST refused too: not there
                ftp.size_reply, ftp.nlst_reply = "550 not a plain file", "550 no listing"
                assert await d.size("x/a.log") is None
                ftp.size_reply = ftp.nlst_reply = ""
                # discard: this node's temporary file of the name goes (nothing else)
                tmp_rel = P.temp_name("x/b.log", d.token("x/b.log"))
                with open(os.path.join(root, "up", "in", *tmp_rel.split("/")), "wb") as fh:
                    fh.write(b"half")
                await d.discard("x/b.log")
                await d.close()
            asyncio.run(main())
            assert sorted(os.listdir(os.path.join(root, "up", "in", "x"))) == ["a.log"]
            assert ("MKD", "/up") in ftp.requests and ("MKD", "/up/in/x") in ftp.requests, \
                ftp.requests
            tmp_name = os.path.basename(P.temp_name("x/b.log", d.token("x/b.log")))
            assert ("DELE", "/up/in/x/" + tmp_name) in ftp.requests, ftp.requests
            # _f() connects by itself; a QUIT that fails still closes the connection
            d2 = P.FtpDestination(dest, timeout=10)
            assert d2._f() is d2.ftp and d2.ftp is not None
            conn = d2.ftp
            conn.sock.shutdown(socket.SHUT_RDWR)   # (the connection broke)
            d2._close()
            assert d2.ftp is None and conn.sock is None and conn.file is None, "closed"
        finally:
            ftp.close()
    print("FTP: plain without the tick, an absolute folder, SIZE refused otherwise, NLST "
          "refused, discard, a QUIT that fails still closes  OK")


# ---------------------------------------------------------------------------- SMB (mocked)
class _Smb:
    """smbclient MOCKED: UNC paths on a folder of this computer, failures to order."""

    def __init__(self, root):
        self.root, self.calls = root, []
        self.stat_error = None

    def _local(self, unc):
        parts = [p for p in unc.split("\\") if p]
        return os.path.join(self.root, *parts[1:])

    def register_session(self, server, **kw):
        self.calls.append(("session", server))

    def reset_connection_cache(self, connection_cache=None):
        self.calls.append(("reset",))

    def makedirs(self, unc, exist_ok=False, **kw):
        os.makedirs(self._local(unc), exist_ok=exist_ok)

    def stat(self, unc, **kw):
        if self.stat_error is not None:
            raise self.stat_error
        return os.stat(self._local(unc))

    def open_file(self, unc, mode="rb", **kw):
        return open(self._local(unc), mode)

    def rename(self, src, dst, **kw):
        if os.path.exists(self._local(dst)):
            raise FileExistsError(errno.EEXIST, "STATUS_OBJECT_NAME_COLLISION")
        os.rename(self._local(src), self._local(dst))

    def remove(self, unc, **kw):
        self.calls.append(("remove", unc))
        os.remove(self._local(unc))


def test_smb_edges():
    with tempfile.TemporaryDirectory() as root:
        fake = _Smb(root)
        P.SmbDestination.client = fake
        try:
            _fails(lambda: P.SmbDestination(_dest(protocol="smb", host="fs", folder="/",
                                                  username="u",
                                                  credentials={"password": "p"}))._connect(),
                   word="the share is missing")
            _fails(lambda: P.SmbDestination(_dest(protocol="smb", host="fs",
                                                  folder="share"))._connect(),
                   word="needs a user name and a password")
            assert fake.calls == [], "nothing asked of the server"
            dest = _dest(protocol="smb", host="fs", folder="share/arch", username="u",
                         credentials={"password": "p"})
            d = P.SmbDestination(dest, timeout=5, salt="node-s")

            async def main():
                await d.connect()
                await d.put(b"one", "a/b.log")
                # a stat that fails otherwise than "not there": an error, said
                fake.stat_error = PermissionError(errno.EACCES, "Access is denied")
                try:
                    await d.size("a/b.log")
                except P.UploadError as e:
                    assert "Access is denied" in str(e), e
                else:
                    raise AssertionError("a refused stat passed")
                fake.stat_error = OSError(errno.ENOENT, "gone")
                assert await d.size("a/b.log") is None, "ENOENT: not there"
                fake.stat_error = None
                # a name taken at the rename: NameTaken, our temporary file removed
                with open(os.path.join(root, "share", "arch", "a", "c.log"), "wb") as fh:
                    fh.write(b"theirs")
                real_size = d._size
                d._size = lambda path: None   # (taken between the check and the rename)
                try:
                    await d.put(b"mine", "a/c.log")
                except P.NameTaken:
                    pass
                else:
                    raise AssertionError("a taken name was written")
                finally:
                    d._size = real_size
                await d.close()
            asyncio.run(main())
            folder = os.path.join(root, "share", "arch", "a")
            assert sorted(os.listdir(folder)) == ["b.log", "c.log"], os.listdir(folder)
            with open(os.path.join(folder, "c.log"), "rb") as fh:
                assert fh.read() == b"theirs"
            assert [c for c in fake.calls if c[0] == "remove"], fake.calls
        finally:
            P.SmbDestination.client = None
    if need("smbclient", what="SMB destinations"):
        import smbclient
        import smbclient._pool as smb_pool

        # smbclient itself: held to one server (once per process)
        d = P.SmbDestination(_dest(protocol="smb", host="fs", folder="share"))
        assert d._smb() is smbclient and d._smb() is smbclient and P._DFS_HELD
        # an smbclient without the DFS hook can't be held: refused, not used
        held, hook = P._DFS_HELD, smb_pool.dfs_request
        P._DFS_HELD = False
        del smb_pool.dfs_request
        try:
            _fails(d._smb, word="no DFS hook")
        finally:
            smb_pool.dfs_request = hook
            P._DFS_HELD = held
    print("SMB (MOCKED): no share, no account, a stat refused, a name taken at the rename; "
          "smbclient held to one server, refused without the DFS hook  OK")


# ---------------------------------------------------------------------------- WebDAV (http)
class _QuirkyDavHandler(srv._DavHandler):
    def _go(self):
        owner = self.server.owner
        mode = owner.modes.get(self.command)
        if mode == "drop":   # (the connection closed without an answer, every time)
            owner.requests.append((self.command, self.path))
            self.body()
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if isinstance(mode, int):
            owner.requests.append((self.command, self.path))
            self.body()
            self.reply(mode, b"", {"Content-Length": "0"} if self.command == "HEAD" else None)
            return
        if mode == "bad-length" and self.command == "HEAD":
            owner.requests.append((self.command, self.path))
            self.send_response(200)
            self.send_header("Content-Length", "lots")
            self.end_headers()
            return
        if mode == "long" and self.command == "PROPFIND":
            owner.requests.append((self.command, self.path))
            self.body()
            self.reply(207, b"<multistatus>" + b" " * 200_000 + b"</multistatus>")
            return
        if owner.close_after:
            self.close_connection = True
            self._close_header = True
        super()._go()

    def send_header(self, keyword, value):
        super().send_header(keyword, value)
        if keyword == "Content-Length" and getattr(self, "_close_header", False):
            super().send_header("Connection", "close")

    do_PUT = do_MKCOL = do_MOVE = do_HEAD = do_PROPFIND = do_DELETE = _go


class PlainDav(srv._Threaded):
    def __init__(self, root, user, password, prefix="/dav"):
        self.root, self.user, self.password, self.prefix = root, user, password, prefix
        self.requests = []
        self.lose_moves = 0
        self.modes = {}
        self.close_after = False
        self.server = srv._HttpTcp(("127.0.0.1", 0), _QuirkyDavHandler)
        self.server.owner = self
        self._serve()


def test_webdav_edges():
    # http:// only with the tick
    _fails(lambda: P.WebDavDestination(_dest(protocol="webdav",
                                             url="http://127.0.0.1:1/dav"))._connect(),
           word="I trust this network")
    with tempfile.TemporaryDirectory() as root:
        dav = PlainDav(root, "arch", "dav-pass")
        try:
            dest = _dest(protocol="webdav", url=f"http://127.0.0.1:{dav.port}/dav/",
                         username="arch", folder="w", plain_trusted=True,
                         credentials={"password": "dav-pass"})
            d = P.WebDavDestination(dest, timeout=10, salt="node-w")

            async def main():
                # a long answer is read to its end (the connection stays usable)
                dav.modes = {"PROPFIND": "long"}
                assert "is there" in await d.check()
                await d.connect()
                await d.put(b"0123456789", "a/one.log")
                assert await d.size("a/one.log") == 10
                # a size it can't tell: there, -1
                dav.modes = {"HEAD": "bad-length"}
                assert await d.size("a/one.log") == -1
                for method, status, word in (("HEAD", 500, "HEAD: HTTP 500"),
                                             ("MKCOL", 403, "MKCOL: HTTP 403 (not allowed)"),
                                             ("PUT", 507, "PUT: HTTP 507 (the server is out "
                                                          "of space)"),
                                             ("MOVE", 502, "MOVE: HTTP 502")):
                    dav.modes = {method: status}
                    d._made.clear()
                    try:
                        await d.put(b"x", f"b/{method.lower()}.log")
                    except P.NameTaken:
                        raise AssertionError(method)
                    except P.UploadError as e:
                        assert str(e) == word, (method, str(e))
                    else:
                        raise AssertionError(f"{method} {status} passed")
                # a MOVE whose name was taken meanwhile (412, not retried): NameTaken, our
                # temporary file deleted
                dav.modes = {"MOVE": 412}
                try:
                    await d.put(b"x", "b/taken.log")
                except P.NameTaken:
                    pass
                else:
                    raise AssertionError("a MOVE 412 passed")
                # a server that drops the connection without an answer, twice: said as such
                dav.modes = {"HEAD": "drop"}
                try:
                    await d.size("a/one.log")
                except P.UploadError as e:
                    assert str(e) == "the connection was closed", e
                else:
                    raise AssertionError("no answer passed")
                assert [r for r in dav.requests if r[0] == "HEAD"][-2:] == [
                    ("HEAD", "/dav/w/a/one.log")] * 2, "tried once more on a new connection"
                # a server that closes after each answer: a new connection each time
                dav.modes = {}
                dav.close_after = True
                await d.put(b"abc", "a/two.log")
                assert await d.size("a/two.log") == 3
                await d.close()
            asyncio.run(main())
            files = sorted(os.path.relpath(os.path.join(p, n), root).replace(os.sep, "/")
                           for p, _d, ns in os.walk(root) for n in ns)
            parts = [f for f in files if f.endswith(".part")]
            assert "w/a/one.log" in files and "w/a/two.log" in files, files
            # (a PUT refused leaves no file; a refused MOVE's temporary file stays for the
            # next try of the same file, except a name taken: removed)
            assert not [f for f in parts if "taken" in f], parts
        finally:
            dav.close()
    print("WebDAV over http:// (with the tick): a long answer, a server that closes after "
          "each answer or drops twice, a size it can't tell, HEAD / MKCOL / PUT / MOVE "
          "refused, a name taken at the MOVE  OK")


# ---------------------------------------------------------------------------- S3
class _QuirkyS3Handler(srv._S3Handler):
    def _go(self):
        owner = self.server.owner
        if owner.status is not None:
            owner.requests.append((self.command, self.path, self.headers.get("Host")))
            self.body()
            self._error(*owner.status)
            return
        super()._go()

    do_HEAD = do_PUT = _go


class QuirkyS3(srv.S3Server):
    def __init__(self, bucket, access_key, secret_key):
        self.bucket, self.access_key, self.secret_key = bucket, access_key, secret_key
        self.objects, self.meta, self.requests = {}, {}, []
        self.checked, self.head_forbidden, self.lose_puts = 0, False, 0
        self.status = None
        self.server = srv._HttpTcp(("127.0.0.1", 0), _QuirkyS3Handler)
        self.server.owner = self
        self._serve()


def test_s3_edges():
    s3 = QuirkyS3("archive-bucket", "AKIATEST", "s3-secret-key")
    try:
        def dest(**kw):
            return _dest(**{"protocol": "s3", "url": f"http://127.0.0.1:{s3.port}",
                            "plain_trusted": True, "bucket": "archive-bucket",
                            "username": "AKIATEST",
                            "credentials": {"secret_key": "s3-secret-key"}, **kw})

        async def main():
            # Test connection: the bucket missing, the key refused
            for d, word in ((P.S3Destination(dest(bucket="other-bucket")),
                             "the bucket: HTTP 404 (there is no such bucket)"),
                            (P.S3Destination(dest(credentials={"secret_key": "wrong"})),
                             "the bucket: HTTP 403 (the access key, secret key or region is "
                             "wrong, or not allowed)")):
                try:
                    await d.check()
                except P.UploadError as e:
                    assert str(e) == word, e
                else:
                    raise AssertionError(word)
            s3.status = (500, "InternalError")
            try:
                await P.S3Destination(dest()).check()
            except P.UploadError as e:
                assert str(e) == "the bucket: HTTP 500", e
            else:
                raise AssertionError("P.S3Destination: not refused")
            s3.status = None
            # an object's size and the SHA-256 the bucket keeps of it
            d = P.S3Destination(dest(folder="pre"), timeout=10)
            await d.connect()
            await d.put(b"payload", "a/x.log")
            assert await d.size("a/x.log") == 7
            assert await d.digest("a/x.log") == hashlib.sha256(b"payload").hexdigest()
            assert await d.digest("a/none.log") is None
            # an error code the bucket names that is no known one: said as its code; one
            # that is no code at all: only the status
            for status, word in (((503, "SlowDown"), "PUT: HTTP 503 (SlowDown)"),
                                 ((500, "<script>"), "PUT: HTTP 500")):
                s3.status = status
                try:
                    await d.put(b"more", "a/y.log")
                except P.UploadError as e:
                    assert str(e) == word, e
                else:
                    raise AssertionError(word)
            s3.status = (500, "InternalError")
            try:
                await d.size("a/x.log")
            except P.UploadError as e:
                assert str(e) == "HEAD: HTTP 500", e   # (a HEAD's answer has no body)
            else:
                raise AssertionError("d.size: not refused")
            s3.status = None
            await d.close()
        asyncio.run(main())
        assert s3.objects == {"pre/a/x.log": b"payload"}, s3.objects
    finally:
        s3.close()
    # virtual-hosted addressing: the connection goes to <bucket>.<endpoint>
    seen = []

    class Recorder:
        def __init__(self, host, port, timeout=None, context=None):
            seen.append((host, port, context is not None))

    real = http.client.HTTPConnection, http.client.HTTPSConnection
    http.client.HTTPConnection = http.client.HTTPSConnection = Recorder
    try:
        P.S3Destination(_dest(protocol="s3", url="http://s3.example:9000", plain_trusted=True,
                              bucket="b-1", s3_addressing="virtual"))._connect()
        P.S3Destination(_dest(protocol="s3", url="https://s3.example",
                              bucket="b-1", s3_addressing="virtual"))._connect()
    finally:
        http.client.HTTPConnection, http.client.HTTPSConnection = real
    assert seen == [("b-1.s3.example", 9000, False), ("b-1.s3.example", 443, True)], seen
    print("S3: the bucket missing / the key refused at Test connection, a size, the SHA-256 "
          "kept, error codes said or left out, virtual-hosted addressing  OK")


# ---------------------------------------------------------------------------- SFTP
def test_sftp_edges():
    if not need("asyncssh", what="SFTP destinations"):
        return
    import asyncssh

    rules = {}

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return password == "sftp-pass"

    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.join(tmp, "root")
        os.mkdir(root)

        class Sftp(asyncssh.SFTPServer):
            def __init__(self, chan):
                super().__init__(chan, chroot=root.encode())

            def _rule(self, op, path):
                fail = rules.get(op)
                if fail is not None and fail[0] in path.decode("utf-8", "replace"):
                    raise fail[1]

            def stat(self, path):
                self._rule("stat", path)
                return super().stat(path)

            def mkdir(self, path, attrs):
                self._rule("mkdir", path)
                return super().mkdir(path, attrs)

            def open(self, path, pflags, attrs):
                self._rule("open", path)
                return super().open(path, pflags, attrs)

            def rename(self, oldpath, newpath):
                self._rule("rename", newpath)
                if rules.get("rename-race"):   # (another one put the name there first)
                    with open(os.path.join(root, newpath.decode().lstrip("/")), "wb") as fh:
                        fh.write(b"theirs")
                    raise asyncssh.SFTPFailure("exists")
                return super().rename(oldpath, newpath)

        host_key = asyncssh.generate_private_key("ssh-ed25519")

        async def main():
            server = await asyncssh.create_server(Server, "127.0.0.1", 0,
                                                  server_host_keys=[host_key],
                                                  sftp_factory=Sftp)
            port = server.sockets[0].getsockname()[1]
            pinned = P.key_line(host_key)

            def dest(**kw):
                return _dest(**{"protocol": "sftp", "host": "127.0.0.1", "port": port,
                                "username": "u", "folder": "up", "host_key": pinned,
                                "credentials": {"password": "sftp-pass"}, **kw})

            async def fails(coro, word, exc=P.UploadError):
                try:
                    await coro
                except exc as e:
                    assert word in str(e), (word, str(e))
                    return e
                raise AssertionError(word)

            try:
                # the host key of a server that is not there: refused, said
                closed = free_port()
                d = P.SftpDestination(dest(port=closed), timeout=15)
                e = await fails(d.fetch_key(), "")
                assert str(e) in ("connection refused", "no answer in time"), e
                await d.close()
                # ... and of this one
                d = P.SftpDestination(dest(), timeout=10)
                line, fp = await d.fetch_key()
                assert line == pinned and fp == host_key.get_fingerprint("sha256")
                await d.close()
                real_get = asyncssh.get_server_host_key

                async def no_key(*_a, **_k):
                    return None

                asyncssh.get_server_host_key = no_key   # (a server that showed none)
                try:
                    d = P.SftpDestination(dest(host_key=""), timeout=10)
                    await fails(d.connect(), "the server showed no host key")
                finally:
                    asyncssh.get_server_host_key = real_get
                await d.close()
                await d.close()   # (twice: nothing to close)
                # a pinned host key or a private key that can't be read
                d = P.SftpDestination(dest(host_key="ssh-ed25519 AAAAnotakey"), timeout=10)
                await fails(d.connect(), "the pinned host key can't be read")
                await d.close()
                d = P.SftpDestination(dest(credentials={"ssh_key": "-----BEGIN nothing"}),
                                      timeout=10)
                await fails(d.connect(), "the private key can't be read")
                await d.close()
                # size() and put() connect by themselves
                d = P.SftpDestination(dest(), timeout=10, salt="node-s")
                assert await d.size("a/none.log") is None
                await d.close()
                d = P.SftpDestination(dest(), timeout=10, salt="node-s")
                await d.put(b"first", "a/one.log")
                assert await d.size("a/one.log") == 5
                # a stat refused (not "no such file"): an error, said
                rules["stat"] = ("one.log", asyncssh.SFTPPermissionDenied("no"))
                await fails(d.size("a/one.log"), "SFTP: permission denied")
                rules.clear()
                # a folder it may not make
                rules["mkdir"] = ("deny", asyncssh.SFTPPermissionDenied("no"))
                await fails(d.put(b"x", "deny/x.log"), "SFTP: permission denied")
                rules.clear()
                # a name there already: NameTaken, our temporary file removed
                await fails(d.put(b"second", "a/one.log"), "is there already", P.NameTaken)
                # an upload of a file refused (the server can't open it), or stopped
                src = os.path.join(tmp, "src.log")
                with open(src, "wb") as fh:
                    fh.write(os.urandom(300_000))
                rules["open"] = ("two", asyncssh.SFTPPermissionDenied("no"))
                await fails(d.put(src, "a/two.log"), "SFTP: permission denied")
                rules.clear()
                d.cancel.set()
                await fails(d.put(src, "a/three.log"), "stopped")
                d.cancel.clear()
                # a rename refused; one that fails because the name was taken meanwhile
                rules["rename"] = ("four", asyncssh.SFTPPermissionDenied("no"))
                await fails(d.put(b"4", "a/four.log"), "SFTP: permission denied")
                rules["rename"] = ("five", asyncssh.SFTPFailure("no"))
                await fails(d.put(b"5", "a/five.log"), "SFTP: the rename failed")
                rules.clear()
                rules["rename-race"] = True
                await fails(d.put(b"6", "a/six.log"), "is there already", P.NameTaken)
                rules.clear()
                # discard: this node's temporary file of the name goes
                await d.discard("a/four.log")
                await d.close()
                d = P.SftpDestination(dest(), timeout=10, salt="node-s")
                await d.discard("a/five.log")   # (connects by itself)
            finally:
                with contextlib.suppress(Exception):
                    await d.close()
                server.close()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(server.wait_closed(), 10)
        asyncio.run(main())
        folder = os.path.join(root, "up", "a")
        names = sorted(os.listdir(folder))
        parts = [n for n in names if n.endswith(".part")]
        assert [n for n in names if not n.endswith(".part")] == ["one.log", "six.log"], names
        with open(os.path.join(folder, "one.log"), "rb") as fh:
            assert fh.read() == b"first", "never written over"
        with open(os.path.join(folder, "six.log"), "rb") as fh:
            assert fh.read() == b"theirs"
        assert not [p for p in parts if "one" in p or "four" in p or "five" in p
                    or "six" in p], parts
    print("SFTP: a host key that can't be fetched, keys that can't be read, size / put "
          "connect by themselves, a stat / folder / upload / rename refused, stopped, a "
          "name taken before or at the rename, discard  OK")


def main():
    test_reasons()
    test_small_parts()
    test_folder_edges()
    test_ftp_edges()
    test_smb_edges()
    test_webdav_edges()
    test_s3_edges()
    test_sftp_edges()
    test_sftp_sha1_rsa_server()
    print("\nPASS: the edges of the archive destinations' protocols")


if __name__ == "__main__":
    main()
