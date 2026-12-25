"""Archive destinations on servers with habits of their own
(ser2netweb/history/archive/protocols.py): each on a small server in this process
(tests/_archive_servers.py) that behaves as some real ones do, through the manager where a
whole round matters.

Checked:
  * FTP: NLST of a missing folder answered with 450 (RFC 959 5.4); SIZE refused in ASCII
    mode; an idle control connection closed while the file is made; a server gone silent at
    the close;
  * FTPS: a data connection ended without TLS's close_notify, or left open;
  * WebDAV: names ending in .part refused (Nextcloud); an address with a space or a letter
    such as ş in its path; no folder given and "//" redirected;
  * S3: a key that may only write at Test connection;
  * an HTTP answer that never ends; a user name left out, a host name that is none;
  * SMB (MOCKED): a name taken at the rename as smbprotocol says it; a stop never waits for
    a log-off;
  * folder: the names are synced too (POSIX); Test connection on Windows.

Run: python3 tests/history/test_history_archive_servers.py
"""
import asyncio
import errno
import os
import random
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._optional import need

from tests import _archive_servers as srv

from ser2netweb.history.archive import protocols as P

MID, MID2 = "a00000000001", "a00000000002"
K1, K2 = f"m-{MID}", f"m-{MID2}"


def _dest(**kw):
    base = {"id": "00000000000000c2", "protocol": "folder", "host": "", "port": 0, "url": "",
            "folder": "", "username": "", "bucket": "", "region": "", "s3_addressing": "path",
            "host_key": "", "ca_file": "", "plain_trusted": False, "service_account": False,
            "credentials": {}}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _config():
    return {"instance_id": "4157000000000008", "admin_ui": {"node_name": "node-s"},
            "mappings": [{"id": m, "name": n, "enabled": False,
                          "serial": {"port": f"/dev/ttyS-{n}"}, "network": {"port": port}}
                         # fixed ports: never started (disabled)
                         for m, n, port in ((MID, "L1", 47231), (MID2, "L2", 47232))]}


def _traffic(a, key=K1, n=10, seed=1, size=16):
    line = a.state.history.line(key)
    rng = random.Random(seed)
    sid = line.open_session("raw", "10.0.0.5:5000", "ali", "operator")
    for i in range(n):
        line.from_device(b"rep%05d " % i + rng.randbytes(size))
    line.close_session(sid, "client-closed")
    a.state.history.store(key).flush().result(timeout=60)


def _add(a, **fields):
    data = {"name": "dest", "format": "jsonl", "gzip": False, "schedule": "hourly",
            "template": "{line}/{seq}.{ext}", "lines": [K1], "plain_trusted": True, **fields}
    return a.loop.run_until_complete(a.state.archive.save_destination(data, user="admin"))


def _round(a, dest):
    return a.loop.run_until_complete(a.state.archive.round(dest.id, ["asked"]))


def _stop(a):
    a.loop.run_until_complete(a.state.archive.close())
    a.loop.run_until_complete(a.state.history.close())


def _tree(root):
    return sorted(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
                  for d, _s, ns in os.walk(root) for n in ns)


# ---------------------------------------------------------------------------- FTP / FTPS
class _FtpHabits(srv._FtpHandler):
    ascii = True

    def handle(self):
        if self.server.owner.idle_s:
            self.connection.settimeout(self.server.owner.idle_s)
        try:
            super().handle()
        except TimeoutError:
            self.server.owner.timed_out += 1
            self.send("421 Idle for too long.")
        except OSError:
            pass

    def end_data(self, conn):
        end = self.server.owner.data_end
        if end == "close" and isinstance(conn, ssl.SSLSocket):   # (no close_notify)
            socket.socket(fileno=conn.detach()).close()
        elif end == "hold" and self.server.owner.requests[-1][0] == "STOR":
            self.server.owner.held.append(conn)
        else:
            super().end_data(conn)

    def command(self, cmd, arg):
        owner = self.server.owner
        if cmd == "TYPE":
            self.ascii = arg.upper().startswith("A")
        elif cmd == "SIZE" and self.ascii and owner.no_ascii_size:
            self.send("550 SIZE not allowed in ASCII mode")
            return True
        elif cmd == "NLST" and owner.nlst_missing and not os.path.isdir(self.path(arg or ".")):
            self.send(f"{owner.nlst_missing} {arg}: No such file or directory")
            return True
        elif cmd == "STOR" and owner.silent is not None:
            self.send("150 send it")
            owner.held.append(self.data_conn())
            owner.silent.set()
            owner.done.wait(60)   # (neither the data nor a command is read any more)
            return False
        elif cmd == "RNTO" and owner.lose_renames and not arg.endswith(".sha256"):
            owner.lose_renames -= 1   # (renamed, the answer lost)
            os.replace(self.rnfr, self.path(arg))
            return False
        return super().command(cmd, arg)


class FtpWithHabits(srv._Threaded):
    def __init__(self, root, tls=None):
        self.root, self.user, self.password, self.tls = root, "arch", "ftp-pass", tls
        self.requests, self.held = [], []
        self.idle_s = self.nlst_missing = self.lose_renames = self.timed_out = 0
        self.data_end, self.no_ascii_size = "", False
        self.session_reuse = False
        self.silent, self.done = None, threading.Event()
        self.server = srv._FtpTcp(("127.0.0.1", 0), _FtpHabits)
        self.server.owner = self
        self._serve()

    def dest(self, **kw):
        return {"protocol": "ftp" if self.tls is None else "ftps", "host": "127.0.0.1",
                "port": self.port, "username": "arch", "folder": "in",
                "credentials": {"password": "ftp-pass"}, **kw}

    def close(self):
        self.done.set()
        for conn in self.held:
            conn.close()
        super().close()


def test_ftp_missing_folder_450():
    with tempfile.TemporaryDirectory() as root, App(_config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        ftp = FtpWithHabits(root)
        ftp.nlst_missing = 450
        try:
            _traffic(a)
            dest = _add(a, **ftp.dest())
            assert _round(a, dest) is True, a.state.archive.status(dest.id)["error"]
            assert _tree(root) == ["in/L1/000001.jsonl", "in/L1/000001.jsonl.sha256"], _tree(root)
            # any other temporary failure of the listing is one
            ftp.nlst_missing = 451
            d = P.FtpDestination(_dest(**ftp.dest(plain_trusted=True)), timeout=10)
            try:
                d._size("new/x.log")
            except Exception as e:
                assert P.reason(e) == "the server refused (FTP 451)", e
            else:
                raise AssertionError("NLST 451 passed")
            d._close()
        finally:
            _stop(a)
            ftp.close()
    print("FTP: a missing folder's listing answered with 450: the file is not there  OK")


def test_ftp_size_not_in_ascii_mode():
    with tempfile.TemporaryDirectory() as root, App(_config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        ftp = FtpWithHabits(root)
        ftp.no_ascii_size = True
        try:
            _traffic(a, K2)
            dest = _add(a, lines=[K1, K2], **ftp.dest())
            ftp.lose_renames = 1
            assert _round(a, dest) is False
            _traffic(a, K1)   # (L1 sends first now: its names are looked up with NLST)
            assert _round(a, dest) is True, a.state.archive.status(dest.id)["error"]
            files = [f for f in _tree(root) if f.endswith(".jsonl")]
            assert files == ["in/L1/000001.jsonl", "in/L2/000001.jsonl"], files
        finally:
            _stop(a)
            ftp.close()
    print("FTP: SIZE asked in binary mode after a listing: a file whose answer was lost is "
          "recognised  OK")


def test_ftp_idle_while_the_file_is_made():
    real_idle = getattr(P, "IDLE_S", None)
    P.IDLE_S = 0.3
    with tempfile.TemporaryDirectory() as root, App(_config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        ftp = FtpWithHabits(root)
        ftp.idle_s = 1.0
        arch = a.state.archive
        real_make = arch._make

        def slow(*args):
            seen = ftp.timed_out
            end = time.monotonic() + 30
            while ftp.timed_out == seen and time.monotonic() < end:
                time.sleep(0.02)   # (until the server ended the idle connection)
            return real_make(*args)

        arch._make = slow
        try:
            _traffic(a)
            dest = _add(a, **ftp.dest())
            assert _round(a, dest) is True, arch.status(dest.id)["error"]
            assert ftp.timed_out >= 1 and len(_tree(root)) == 2, (ftp.timed_out, _tree(root))
            # a server that knows no NOOP is there all the same
            d = P.FtpDestination(_dest(**ftp.dest(plain_trusted=True)), timeout=10)
            d._connect()
            conn, d._used = d.ftp, 0.0
            conn.voidcmd = lambda cmd: (_ for _ in ()).throw(
                P.ftplib.error_perm("500 NOOP not understood"))
            assert d._f() is conn
            del conn.voidcmd
            d._close()
        finally:
            P.IDLE_S = real_idle
            _stop(a)
            ftp.close()
    print("FTP: a control connection the server closed while the file was made is made "
          "again  OK")


def _pki(tmp):
    from tests._pki import TestCA
    ca = TestCA(tmp)
    cert, key = ca.issue(tmp, "server", ["127.0.0.1"])
    return ca, srv.server_context(cert, key)


def test_ftps_data_connection_ends():
    if not need("cryptography", what="FTPS (a test CA)"):
        return
    real = getattr(P, "CLOSE_S", None)
    P.CLOSE_S = 0.5
    with tempfile.TemporaryDirectory() as tmp:
        ca, ctx = _pki(tmp)
        payload = random.Random(5).randbytes(300_000)
        for how in ("", "close", "hold"):
            root = os.path.join(tmp, "root-" + how)
            os.mkdir(root)
            ftp = FtpWithHabits(root, ctx)
            ftp.data_end = how
            try:
                d = P.FtpDestination(_dest(**ftp.dest(ca_file=ca.path)), timeout=6)

                async def go():
                    await d.connect()
                    await d.put(payload, "a/b.log")
                    size = await d.size("a/b.log")
                    await d.close()
                    return size

                assert asyncio.run(go()) == len(payload), how
                assert _tree(root) == ["in/a/b.log"], (how, _tree(root))
            finally:
                ftp.close()
    P.CLOSE_S = real
    print("FTPS: a data connection closed without close_notify, or left open: the server's "
          "reply decides  OK")


def test_stop_with_a_silent_ftp_server():
    with tempfile.TemporaryDirectory() as root, App(_config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        ftp = FtpWithHabits(root)
        ftp.silent = threading.Event()
        arch = a.state.archive
        try:
            _traffic(a, n=2000, size=8000)   # (more than the sockets' buffers take)
            dest = _add(a, **ftp.dest())

            async def go():
                await arch.start()
                arch.upload_now(dest.id)
                assert await asyncio.to_thread(ftp.silent.wait, 60), "nothing sent"
                t0 = time.monotonic()
                await arch.close()
                return time.monotonic() - t0

            took = a.loop.run_until_complete(go())
            assert ftp.silent.is_set() and took < 10, f"close() took {took:.1f} s"
            end = time.monotonic() + 10
            while time.monotonic() < end and any(
                    t.name.startswith("history-archive-upload") for t in threading.enumerate()):
                time.sleep(0.05)
            left = [t.name for t in threading.enumerate() if "archive-upload" in t.name]
            assert not left, left
            # a QUIT that gets no answer, without a stop: waited for only shortly
            ftp.silent.clear()
            d = P.FtpDestination(_dest(**ftp.dest(plain_trusted=True)), timeout=25)
            d._connect()
            conn = d.ftp
            conn.putcmd = lambda line: None   # (the server never sees it)
            t0 = time.monotonic()
            d._close()
            assert time.monotonic() - t0 < 15 and conn.sock is None
        finally:
            _stop(a)
            ftp.close()
    print("FTP: a stop does not wait for a server gone silent  OK")


# ---------------------------------------------------------------------------- WebDAV
class _DavHabits(srv._DavHandler):
    def _go(self):
        owner = self.server.owner
        if owner.endless:
            self.body()
            self.send_response(207)
            self.end_headers()   # (no length: until the connection ends)
            try:
                while not owner.done.is_set():
                    self.wfile.write(b" " * 65536)
                    owner.sent += 65536
            except OSError:
                pass
            self.close_connection = True
            return
        if owner.no_part and self.command == "PUT" and self.path.endswith(".part"):
            self.body()
            self.reply(400)
            return
        if owner.clean and "//" in self.path:
            self.body()
            self.reply(301, b"", {"Location": self.path.replace("//", "/")})
            return
        super()._go()

    do_PUT = do_MKCOL = do_MOVE = do_HEAD = do_PROPFIND = do_DELETE = _go


class DavWithHabits(srv._Threaded):
    def __init__(self, root, prefix="/dav"):
        self.root, self.user, self.password, self.prefix = root, "arch", "dav-pass", prefix
        self.requests, self.lose_moves, self.sent = [], 0, 0
        self.no_part = self.clean = self.endless = False
        self.done = threading.Event()
        self.server = srv._HttpTcp(("127.0.0.1", 0), _DavHabits)
        self.server.owner = self
        self._serve()

    def dest(self, path="/dav", **kw):
        return {"protocol": "webdav", "url": f"http://127.0.0.1:{self.port}{path}",
                "username": "arch", "credentials": {"password": "dav-pass"}, **kw}

    def close(self):
        self.done.set()
        super().close()


def test_webdav_part_refused():
    with tempfile.TemporaryDirectory() as root, App(_config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        dav = DavWithHabits(root)
        dav.no_part = True
        try:
            _traffic(a)
            dest = _add(a, **dav.dest(folder="w"))
            assert _round(a, dest) is True, a.state.archive.status(dest.id)["error"]
            assert _tree(root) == ["w/L1/000001.jsonl", "w/L1/000001.jsonl.sha256"], _tree(root)
            # discard: this node's temporary file, also one of a version before
            d = P.WebDavDestination(_dest(**dav.dest(folder="w", plain_trusted=True)))
            tmp = d.temp("L1/x.log")
            assert not tmp.endswith(".part")
            old = P.temp_name("L1/x.log", d.token("L1/x.log"))
            for name in (tmp, old, "L1/.x.log.0badc0de.part"):
                with open(os.path.join(root, "w", *name.split("/")), "wb") as fh:
                    fh.write(b"half")
            asyncio.run(d.discard("L1/x.log"))
            left = [f for f in _tree(root) if "/.x.log" in f]
            assert left == ["w/L1/.x.log.0badc0de.part"], left
        finally:
            _stop(a)
            dav.close()
    print("WebDAV: a server that refuses names ending in .part  OK")


def test_webdav_addresses():
    for prefix, typed in (("/dav/Arşiv", "/dav/Arşiv"), ("/dav/Traffic history",
                                                         "/dav/Traffic history/"),
                          ("/dav/Arşiv", "/dav/Ar%C5%9Fiv"), ("/dav/100% a", "/dav/100% a")):
        with tempfile.TemporaryDirectory() as root:
            dav = DavWithHabits(root, prefix)
            try:
                d = P.WebDavDestination(_dest(**dav.dest(typed, folder="w", plain_trusted=True)),
                                        timeout=10)

                async def go():
                    said = await d.check()
                    await d.put(b"0123", "a/x.log")
                    await d.close()
                    return said

                assert "is there" in asyncio.run(go()), typed
                assert _tree(root) == ["w/a/x.log"], (typed, _tree(root))
            finally:
                dav.close()
    # an S3 endpoint with such a path; a host name with other letters goes as it is asked for
    s3 = P.S3Destination(_dest(protocol="s3", url="https://nas.example/s 3", bucket="b",
                               username="k", credentials={"secret_key": "s"}))
    assert s3._signed("HEAD", "x.log", P.sigv4.EMPTY_SHA256)[0] == "/s%203/b/x.log"
    d = P.WebDavDestination(_dest(protocol="webdav", url="https://arşiv.example:8443/d"))
    assert d._host_header() == "xn--ariv-65a.example:8443", d._host_header()
    # no folder: "/dav/" is asked for, not "/dav//"
    with tempfile.TemporaryDirectory() as root:
        dav = DavWithHabits(root)
        dav.clean = True
        try:
            d = P.WebDavDestination(_dest(**dav.dest(plain_trusted=True)), timeout=10)
            assert "is there" in asyncio.run(d.check())
        finally:
            dav.close()
    print("WebDAV: an address with a space, other letters, a %, or encoded already; no "
          "folder  OK")


def test_endless_answer():
    with tempfile.TemporaryDirectory() as root:
        for cancel in (False, True):
            dav = DavWithHabits(root)
            dav.endless = True
            d = P.WebDavDestination(_dest(**dav.dest(plain_trusted=True)), timeout=5)
            if cancel:
                d.cancel.set()
            got = []
            t = threading.Thread(target=lambda d=d, got=got: got.append(_said(
                lambda: d._request("PROPFIND", "/dav/", d._headers()))), daemon=True)
            t.start()
            t.join(20)
            try:
                assert got, f"still reading after {dav.sent // 1024 // 1024} MB"
                assert got == ["stopped"] if cancel else got[0][0] == 207, got
                assert d.conn is None or cancel, "the connection is not used again"
            finally:
                dav.close()
                d._close()
    print("HTTP: an answer that never ends is read only so far, and not after a stop  OK")


def _said(fn):
    try:
        return fn()
    except Exception as e:
        return P.reason(e)


# ---------------------------------------------------------------------------- S3
class _S3Habits(srv._S3Handler):
    def _go(self):
        owner = self.server.owner
        bucket_itself = self.path.partition("?")[0].strip("/") == owner.bucket
        problem = self._check(b"") if bucket_itself else ""
        if bucket_itself:
            owner.requests.append((self.command, self.path, None))
            self._error(403, problem or "AccessDenied")   # (it may not list)
            return
        super()._go()

    do_HEAD = do_PUT = do_GET = _go


def test_s3_write_only_key():
    s3 = srv.S3Server("archive-bucket", "AKIATEST", "s3-secret-key")
    s3.server.RequestHandlerClass = _S3Habits
    try:
        def dest(secret):
            return _dest(protocol="s3", url=f"http://127.0.0.1:{s3.port}", plain_trusted=True,
                         bucket="archive-bucket", username="AKIATEST",
                         credentials={"secret_key": secret})
        said = asyncio.run(P.S3Destination(dest("s3-secret-key"), timeout=10).check())
        assert "may not list" in said, said
        try:
            asyncio.run(P.S3Destination(dest("wrong"), timeout=10).check())
        except P.UploadError as e:
            assert str(e).startswith("the bucket: HTTP 403 (the access key, secret key"), e
        else:
            raise AssertionError("a wrong key passed")
    finally:
        s3.close()
    print("S3: Test connection with a key that may only write, and with a wrong one  OK")


# ---------------------------------------------------------------------------- settings
def test_settings_that_are_none():
    with App(_config()) as a:
        a.loop.run_until_complete(a.state.history.start())
        arch = a.state.archive
        try:
            _traffic(a)
            wants = []
            if need("asyncssh", what="SFTP destinations"):
                key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                wants += [({"protocol": "sftp", "host": "127.0.0.1", "host_key": key},
                           "SFTP needs a user name"),
                          ({"protocol": "sftp", "host": "nas..lan", "username": "u",
                            "host_key": key}, "the host name is not one")]
            wants += [({"protocol": "ftp", "host": "nas..lan"}, "the host name is not one"),
                      ({"protocol": "webdav", "url": "http://nas..lan/dav"},
                       "the host name is not one")]
            for n, (fields, want) in enumerate(wants):
                dest = _add(a, name=f"d{n}", credentials={"password": "p"}, **fields)
                got = a.loop.run_until_complete(arch.test(dest))
                assert got == {"ok": False, "detail": want}, (fields, got)
                assert _round(a, dest) is False
                assert arch.status(dest.id)["error"] == want, arch.status(dest.id)["error"]
        finally:
            _stop(a)
    refused = ValueError("Failed to connect to 'fs:445'")   # (as smbprotocol says it)
    refused.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, "refused")
    assert P.reason(refused) == "connection refused"
    assert P.reason(ValueError("x")) == "a setting of the destination can't be used"
    print("no SFTP user name, a host name that is none: said as such  OK")


# ---------------------------------------------------------------------------- SMB (mocked)
def test_smb_rename_and_stop():
    if need("smbclient", what="SMB destinations"):
        from smbprotocol.exceptions import SMBOSError
        taken = SMBOSError(0xC0000035, "x")
    else:
        taken = OSError(errno.EEXIST, "File exists")
    assert not isinstance(taken, FileExistsError) or type(taken) is FileExistsError

    class Client:
        def rename(self, *_a, **_k):
            raise error

        def reset_connection_cache(self, connection_cache=None):
            ended.append("asked")

    class Connection:
        def disconnect(self, close=True, timeout=None):
            ended.append(close)

    ended = []
    P.SmbDestination.client = Client()
    try:
        d = P.SmbDestination(_dest(protocol="smb", host="fs", folder="share", username="u",
                                   credentials={"password": "p"}))
        for error, exc in ((taken, P.NameTaken),
                           (PermissionError(errno.EACCES, "no"), PermissionError)):
            try:
                d._rename("a/.x.part", "a/x.log")
            except exc:
                pass
            else:
                raise AssertionError(exc.__name__)
        # a stop: the connection ends without the log-off, which waits without a limit
        d.cache["fs:445"] = Connection()
        d.cancel.set()
        asyncio.run(d.close())
        assert ended == [False] and not d.cache, ended
        d.cancel.clear()
        asyncio.run(d.close())
        assert ended == [False, "asked"], ended
    finally:
        P.SmbDestination.client = None
    print("SMB (MOCKED): a name taken at the rename; no log-off at a stop  OK")


# ---------------------------------------------------------------------------- folder
def test_folder_names_synced():
    with tempfile.TemporaryDirectory() as tmp:
        d = P.FolderDestination(_dest(folder=os.path.join(tmp, "usb", "node")))
        if os.name == "posix":
            synced, real = [], os.fsync

            def fsync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    synced.append((os.fstat(fd).st_ino, sorted(os.listdir(fd))))
                real(fd)

            os.fsync = fsync
            try:
                asyncio.run(d.put(b"x", "line/day/a.log"))
            finally:
                os.fsync = real
            where = {os.stat(p).st_ino: os.path.relpath(p, tmp) for p in (
                tmp, *(os.path.join(tmp, *parts) for parts in (
                    ("usb",), ("usb", "node"), ("usb", "node", "line"),
                    ("usb", "node", "line", "day"))))}
            seen = [(where[ino], names) for ino, names in synced]
            assert seen[-1] == ("usb/node/line/day", ["a.log"]), seen
            for folder, name in ((".", "usb"), ("usb", "node"), ("usb/node", "line"),
                                 ("usb/node/line", "day")):
                assert (folder, [name]) in seen, (folder, seen)
        # Windows: os.access says yes to every folder, so the test does not claim it
        real_platform, sys.platform = sys.platform, "win32"
        try:
            d = P.FolderDestination(_dest(folder=tmp, service_account=True))
            said = d._check_sync()
        finally:
            sys.platform = real_platform
        assert "can be written" not in said and "first upload" in said, said
    print("folder: the file's name and its new folders are synced; Test connection on "
          "Windows says what it knows  OK")


TESTS = [test_ftp_missing_folder_450, test_ftp_size_not_in_ascii_mode,
         test_ftp_idle_while_the_file_is_made, test_ftps_data_connection_ends,
         test_stop_with_a_silent_ftp_server, test_webdav_part_refused, test_webdav_addresses,
         test_endless_answer, test_s3_write_only_key, test_settings_that_are_none,
         test_smb_rename_and_stop, test_folder_names_synced]


def main():
    for test in TESTS:
        test()
    print("\nPASS: archive destinations on servers with habits of their own")


if __name__ == "__main__":
    main()
