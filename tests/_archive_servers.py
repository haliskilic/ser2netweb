"""Small servers of the protocols an archive destination speaks, for
tests/history/test_history_archive_protocols.py: in this process, on 127.0.0.1 and a port the
system picks, keeping what they receive in a folder.

    FtpServer(root, user, password, tls_context=None)   FTP, and FTPS (AUTH TLS) with a
                                                         server TLS context; a data
                                                         connection must resume the control
                                                         connection's TLS session, as
                                                         vsftpd's require_ssl_reuse asks
                                                         (session_reuse=False: need not)
    WebDavServer(root, user, password, tls_context)     PUT, MKCOL, MOVE, HEAD, PROPFIND
    S3Server(root, bucket, access_key, secret_key, tls_context=None)
                                                         HEAD / PUT of objects, the SigV4
                                                         signature checked
Each: .port, .close(), and .requests (what it was asked). Standard library only.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import os
import socket
import socketserver
import ssl
import threading
import urllib.parse

from ser2netweb.history.archive import sigv4


class _Threaded:
    server: socketserver.BaseServer

    def _serve(self) -> None:
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------------------- FTP
class _NewSession(Exception):
    """A data connection that did not resume the control connection's TLS session."""


class _FtpHandler(socketserver.StreamRequestHandler):
    server: "_FtpTcp"

    def send(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def path(self, arg: str) -> str:
        rel = arg.strip().lstrip("/")
        full = os.path.normpath(os.path.join(self.server.owner.root, rel))
        if not full.startswith(os.path.normpath(self.server.owner.root)):
            raise PermissionError(arg)
        return full

    def data_conn(self) -> socket.socket:
        conn, _addr = self.pasv.accept()
        self.pasv.close()
        self.pasv = None
        if self.prot_p:
            conn = self.server.owner.tls.wrap_socket(conn, server_side=True)
            if self.server.owner.session_reuse and not conn.session_reused:
                self.end_data(conn)
                raise _NewSession
        return conn

    def end_data(self, conn: socket.socket) -> None:
        if isinstance(conn, ssl.SSLSocket):
            try:
                conn.unwrap()
            except (OSError, ssl.SSLError):
                pass
        conn.close()

    def handle(self) -> None:
        owner = self.server.owner
        self.pasv = None
        self.prot_p = False
        self.user = None
        self.logged_in = False
        self.rnfr = None
        self.send("220 test ftp")
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            cmd, _sep, arg = line.partition(" ")
            cmd = cmd.upper()
            owner.requests.append((cmd, arg if cmd != "PASS" else "***"))
            try:
                if not self.command(cmd, arg):
                    return
            except PermissionError:
                self.send("550 not allowed")
            except FileNotFoundError:
                self.send("550 no such file")
            except _NewSession:
                self.send("522 TLS session of the data connection not resumed")

    def command(self, cmd: str, arg: str) -> bool:
        owner = self.server.owner
        if cmd == "AUTH" and owner.tls is not None:
            self.send("234 go ahead")
            try:
                self.connection = owner.tls.wrap_socket(self.connection, server_side=True)
            except (ssl.SSLError, OSError):   # (a client that does not trust it)
                return False
            self.rfile = self.connection.makefile("rb")
            self.wfile = self.connection.makefile("wb")
            return True
        if cmd == "AUTH":
            self.send("502 no TLS here")
        elif cmd == "USER":
            if owner.tls is not None and not isinstance(self.connection, ssl.SSLSocket):
                self.send("530 TLS first")
                return True
            self.user = arg
            self.send("331 password")
        elif cmd == "PASS":
            self.logged_in = (self.user, arg) == (owner.user, owner.password)
            self.send("230 in" if self.logged_in else "530 wrong password")
        elif cmd == "QUIT":
            self.send("221 bye")
            return False
        elif not self.logged_in:
            self.send("530 sign in first")
        elif cmd == "PBSZ":
            self.send("200 PBSZ=0")
        elif cmd == "PROT":
            self.prot_p = arg.upper() == "P"
            self.send("200 protection " + arg)
        elif cmd in ("TYPE", "NOOP"):
            self.send("200 ok")
        elif cmd == "PWD":
            self.send('257 "/"')
        elif cmd == "CWD":
            if os.path.isdir(self.path(arg)):
                self.send("250 ok")
            else:
                self.send("550 no such folder")
        elif cmd == "MKD":
            p = self.path(arg)
            if os.path.exists(p):
                self.send("550 exists")
            else:
                os.mkdir(p)
                self.send(f'257 "{arg}" created')
        elif cmd == "SIZE":
            p = self.path(arg)
            if os.path.isfile(p):
                self.send(f"213 {os.path.getsize(p)}")
            else:
                self.send("550 no such file")
        elif cmd == "PASV":
            self.pasv = socket.socket()
            self.pasv.bind(("127.0.0.1", 0))
            self.pasv.listen(1)
            port = self.pasv.getsockname()[1]
            self.send(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})")
        elif cmd == "NLST":
            p = self.path(arg or ".")
            self.send("150 here")
            conn = self.data_conn()
            names = sorted(os.listdir(p)) if os.path.isdir(p) else []
            conn.sendall("".join(n + "\r\n" for n in names).encode())
            self.end_data(conn)
            self.send("226 done")
        elif cmd == "STOR":
            p = self.path(arg)
            self.send("150 send it")
            conn = self.data_conn()
            with open(p, "wb") as fh:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
            self.end_data(conn)
            self.send("226 stored")
        elif cmd == "RNFR":
            self.rnfr = self.path(arg)
            self.send("350 and to?" if os.path.exists(self.rnfr) else "550 no such file")
        elif cmd == "RNTO":
            target = self.path(arg)
            os.replace(self.rnfr, target)
            self.send("250 renamed")
        else:
            self.send("502 not here")
        return True


class _FtpTcp(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    owner: "FtpServer"


class FtpServer(_Threaded):
    def __init__(self, root: str, user: str, password: str,
                 tls_context: ssl.SSLContext | None = None, session_reuse: bool = True) -> None:
        self.root, self.user, self.password, self.tls = root, user, password, tls_context
        self.session_reuse = session_reuse
        self.requests: list[tuple[str, str]] = []
        self.server = _FtpTcp(("127.0.0.1", 0), _FtpHandler)
        self.server.owner = self
        self._serve()


# ---------------------------------------------------------------------------- HTTP
class _HttpTcp(http.server.ThreadingHTTPServer):
    daemon_threads = True
    owner: object


class _HttpHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _HttpTcp

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
        self.send_response(status)
        for k, v in (headers or {}).items():   # (a value may hold what the request sent)
            self.send_header(k, str(v).replace("\r", "").replace("\n", ""))
        if "Content-Length" not in (headers or {}):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""


class _DavHandler(_HttpHandler):
    def _authorized(self) -> bool:
        owner = self.server.owner
        want = "Basic " + base64.b64encode(f"{owner.user}:{owner.password}".encode()).decode()
        if self.headers.get("Authorization") != want:
            self.body()
            self.reply(401, b"", {"WWW-Authenticate": 'Basic realm="dav"'})
            return False
        return True

    def _file(self, path: str) -> str:
        owner = self.server.owner
        rel = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
        if not rel.startswith(owner.prefix):
            raise PermissionError(rel)
        rel = rel[len(owner.prefix):].strip("/")
        full = os.path.normpath(os.path.join(owner.root, rel))
        if not full.startswith(os.path.normpath(owner.root)):
            raise PermissionError(rel)
        return full

    def _go(self) -> None:
        owner = self.server.owner
        owner.requests.append((self.command, self.path))
        if not self._authorized():
            return
        try:
            f = self._file(self.path)
        except PermissionError:
            self.body()
            self.reply(403)
            return
        if self.command == "PUT":
            data = self.body()
            if not os.path.isdir(os.path.dirname(f)):
                self.reply(409)
                return
            with open(f, "wb") as fh:
                fh.write(data)
            self.reply(201)
        elif self.command == "MKCOL":
            self.body()
            if os.path.exists(f):
                self.reply(405)
            elif not os.path.isdir(os.path.dirname(f.rstrip("/"))):
                self.reply(409)
            else:
                os.mkdir(f)
                self.reply(201)
        elif self.command == "MOVE":
            self.body()
            target = self._file(self.headers.get("Destination", ""))
            if os.path.exists(target) and self.headers.get("Overwrite") == "F":
                self.reply(412)
                return
            os.replace(f, target)
            if owner.lose_moves:   # (moved, and the answer lost on the way)
                owner.lose_moves -= 1
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.reply(201)
        elif self.command == "DELETE":
            self.body()
            if os.path.isfile(f):
                os.remove(f)
                self.reply(204)
            else:
                self.reply(404)
        elif self.command == "HEAD":
            if os.path.isfile(f):
                self.reply(200, headers={"Content-Length": str(os.path.getsize(f))})
            else:
                self.reply(404)
        elif self.command == "PROPFIND":
            self.body()
            self.reply(207 if os.path.exists(f) else 404, b"<multistatus/>",
                       {"Content-Type": "application/xml"})
        else:
            self.body()
            self.reply(405)

    do_PUT = do_MKCOL = do_MOVE = do_HEAD = do_PROPFIND = do_DELETE = _go


class WebDavServer(_Threaded):
    def __init__(self, root: str, user: str, password: str, tls_context: ssl.SSLContext,
                 prefix: str = "/dav/files/arch") -> None:
        self.root, self.user, self.password, self.prefix = root, user, password, prefix
        self.requests: list[tuple[str, str]] = []
        self.lose_moves = 0
        self.server = _HttpTcp(("127.0.0.1", 0), _DavHandler)
        self.server.socket = tls_context.wrap_socket(self.server.socket, server_side=True)
        self.server.owner = self
        self._serve()


class _S3Handler(_HttpHandler):
    def _check(self, payload: bytes) -> str:
        """"" when the request is signed right, else the S3 error code."""
        owner = self.server.owner
        auth = self.headers.get("Authorization", "")
        if not auth.startswith(sigv4.ALGORITHM + " "):
            return "AccessDenied"
        fields = dict(p.strip().split("=", 1) for p in auth[len(sigv4.ALGORITHM) + 1:].split(","))
        cred = fields.get("Credential", "").split("/")
        if cred[0] != owner.access_key:
            return "InvalidAccessKeyId"
        signed = fields.get("SignedHeaders", "").split(";")
        if "host" not in signed or "x-amz-date" not in signed or \
                "x-amz-content-sha256" not in signed:
            return "AccessDenied"
        claimed = self.headers.get("x-amz-content-sha256", "")
        if claimed != hashlib.sha256(payload).hexdigest():
            return "XAmzContentSHA256Mismatch"
        headers = {h: self.headers.get(h, "") for h in signed}
        path, _q, query = self.path.partition("?")
        want = sigv4.authorization(self.command, path, dict(urllib.parse.parse_qsl(query)),
                                   headers, claimed, owner.access_key, owner.secret_key,
                                   cred[2], cred[3], self.headers.get("x-amz-date", ""))
        if want != auth:
            return "SignatureDoesNotMatch"
        owner.checked += 1
        return ""

    def _error(self, status: int, code: str) -> None:
        self.reply(status, f"<Error><Code>{code}</Code></Error>".encode(),
                   {"Content-Type": "application/xml"})

    def _go(self) -> None:
        owner = self.server.owner
        owner.requests.append((self.command, self.path, self.headers.get("Host")))
        payload = self.body()
        problem = self._check(payload)
        if problem:
            self._error(403, problem)
            return
        path = urllib.parse.unquote(self.path.partition("?")[0])
        bucket, _sep, key = path.lstrip("/").partition("/")
        if bucket != owner.bucket:
            self._error(404, "NoSuchBucket")
            return
        if not key:
            self.reply(200 if self.command == "HEAD" else 405)
            return
        if self.command == "HEAD":
            if owner.head_forbidden:   # (a key that may only write)
                self._error(403, "AccessDenied")
                return
            hdrs = None
            if key in owner.objects:
                hdrs = {"Content-Length": str(len(owner.objects[key]))}
                if owner.meta.get(key):
                    hdrs["x-amz-meta-sha256"] = owner.meta[key]
            self.reply(200 if key in owner.objects else 404, headers=hdrs)
        elif self.command == "PUT":
            if self.headers.get("If-None-Match") == "*" and key in owner.objects:
                self._error(412, "PreconditionFailed")
                return
            owner.objects[key] = payload
            owner.meta[key] = self.headers.get("x-amz-meta-sha256", "")
            if owner.lose_puts and not key.endswith(".sha256"):   # (stored, answer lost)
                owner.lose_puts -= 1
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.reply(200, b"", {"ETag": '"' + hashlib.md5(payload).hexdigest() + '"'})
        else:
            self.reply(405)

    do_HEAD = do_PUT = _go


class S3Server(_Threaded):
    def __init__(self, bucket: str, access_key: str, secret_key: str,
                 tls_context: ssl.SSLContext | None = None) -> None:
        self.bucket, self.access_key, self.secret_key = bucket, access_key, secret_key
        self.objects: dict[str, bytes] = {}
        self.meta: dict[str, str] = {}
        self.requests: list[tuple] = []
        self.checked = 0
        self.head_forbidden = False
        self.lose_puts = 0
        self.server = _HttpTcp(("127.0.0.1", 0), _S3Handler)
        if tls_context is not None:
            self.server.socket = tls_context.wrap_socket(self.server.socket, server_side=True)
        self.server.owner = self
        self._serve()


def server_context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
