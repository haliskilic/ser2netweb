"""The kinds of archive destination and how a file gets there.

    dest = open_destination(config.ArchiveDestination)
    await dest.connect()                      # HostKeyUnknown / HostKeyChanged / UploadError
    if not await dest.exists("a/b.log"): ...
    await dest.put("/tmp/x", "a/b.log")       # (also bytes) folders made, temp name, rename
    await dest.close()

Paths are relative to the destination's folder (its remote folder, S3 prefix, share
folder) and use "/". put() makes the folders a file needs, writes it under a temporary
name next to it (".<name>.part") and renames it into place where the protocol can rename
(every kind but S3, where an object appears whole or not at all); a name that is taken is
an error (the manager picks another before), so nothing is ever written over, and nothing
is ever deleted.

  folder   a folder of this computer: a disk, a mounted SMB / NFS share, a Windows UNC path
           (\\\\server\\share\\folder)
  sftp     SFTP over SSH (asyncssh, the "sftp" extra): the server's host key is pinned. With
           none pinned yet, connect() raises HostKeyUnknown with the key and its
           fingerprint, for an admin to confirm; another key than the pinned one raises
           HostKeyChanged. Password or private key (OpenSSH / PEM, with its passphrase).
  ftps     FTP with explicit TLS (AUTH TLS, the data channel protected too, its TLS
           session reused as servers such as vsftpd require), the certificate verified
           against the system's CAs or the destination's CA file
  ftp      plain FTP: the password and the files cross the network in clear (only with
           the destination's "I trust this network")
  smb      SMB 2/3 (smbprotocol, the "smb" extra), encrypted unless the destination
           trusts the network
  webdav   WebDAV over HTTPS (PUT, MKCOL, MOVE without overwriting; basic authentication)
  s3       S3-compatible storage (PUT signed with AWS Signature Version 4; path-style or
           virtual-hosted addressing)

Blocking libraries (ftplib, smbprotocol, http.client, file I/O) run in a worker thread;
asyncssh on the event loop.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import ftplib
import hashlib
import http.client
import io
import os
import posixpath
import shutil
import socket
import ssl
import urllib.parse
from dataclasses import dataclass
from typing import IO, Any, Optional, Union

from . import sigv4

TIMEOUT_S = 30.0
Source = Union[str, bytes]   # a local file's path, or the bytes themselves


@dataclass(frozen=True)
class Protocol:
    name: str
    title: str
    dist: str = ""        # the optional package it needs ("" none)
    module: str = ""      # ... imported as
    extra: str = ""       # ... and the pip extra that brings it
    port: int = 0         # its default port (0: none)


PROTOCOLS: dict[str, Protocol] = {p.name: p for p in (
    Protocol("folder", "Folder (this computer, a mounted share, a UNC path)"),
    Protocol("sftp", "SFTP (SSH)", "asyncssh", "asyncssh", "sftp", 22),
    Protocol("ftps", "FTPS (FTP over TLS)", port=21),
    Protocol("ftp", "FTP (no encryption)", port=21),
    Protocol("smb", "SMB (Windows share)", "smbprotocol", "smbclient", "smb", 445),
    Protocol("webdav", "WebDAV (HTTPS)", port=443),
    Protocol("s3", "S3-compatible storage", port=443),
)}


class UploadError(Exception):
    """A destination that can't be reached or refuses (the text says why; never a
    secret)."""


class HostKeyUnknown(UploadError):
    """An SFTP server whose host key is not pinned yet: `key` (OpenSSH public key line)
    and `fingerprint` (SHA256:...) for an admin to confirm."""

    def __init__(self, key: str, fingerprint: str, text: str = "") -> None:
        super().__init__(text or f"the server's host key is not confirmed yet ({fingerprint})")
        self.key, self.fingerprint = key, fingerprint


class HostKeyChanged(HostKeyUnknown):
    """An SFTP server that showed another host key than the pinned one."""


_LOADED: dict[tuple[str, str], Optional[Any]] = {}


def unavailable(protocol: str) -> Optional[Any]:
    """optional.Problem when the protocol's package can't be used (None: it can). Asked
    once per package (a package installed later is used after a restart, as its hint
    says)."""
    p = PROTOCOLS.get(protocol)
    if p is None or not p.dist:
        return None
    key = (p.dist, p.module)
    if key not in _LOADED:
        from ... import optional

        _mod, _LOADED[key] = optional.load(p.module, p.dist, p.module)
    return _LOADED[key]


def default_port(protocol: str) -> int:
    p = PROTOCOLS.get(protocol)
    return p.port if p is not None else 0


def _source(src: Source) -> tuple[IO[bytes], int]:
    if isinstance(src, (bytes, bytearray)):
        return io.BytesIO(bytes(src)), len(src)
    fh = open(src, "rb")
    return fh, os.fstat(fh.fileno()).st_size


def temp_name(path: str) -> str:
    folder, _sep, name = path.rpartition("/")
    return (folder + "/" if folder else "") + f".{name}.part"


def _creds(dest: Any) -> dict[str, str]:
    c = getattr(dest, "credentials", None) or {}
    return {k: v for k, v in c.items() if isinstance(v, str) and v}


def tls_context(ca_file: str = "") -> ssl.SSLContext:
    """A client context that verifies the server's certificate and name (the system's CAs,
    or `ca_file` for a private CA)."""
    ctx = ssl.create_default_context(cafile=ca_file or None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _reason(e: BaseException) -> str:
    """A library's error as one line for the status (no secrets go into them)."""
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"the server's certificate is not trusted: {e.verify_message or e}"
    if isinstance(e, socket.timeout) or isinstance(e, TimeoutError):
        return "no answer in time"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, socket.gaierror):
        return f"unknown host: {e.strerror or e}"
    if isinstance(e, OSError) and e.strerror:
        return f"{e.strerror}" + (f": {e.filename}" if e.filename else "")
    text = str(e).strip() or type(e).__name__
    return text.splitlines()[0][:300]


class Destination:
    """See the module docstring."""

    renames = True

    def __init__(self, dest: Any, timeout: float = TIMEOUT_S) -> None:
        self.dest = dest
        self.timeout = timeout

    async def connect(self) -> None:
        raise NotImplementedError

    async def exists(self, path: str) -> bool:
        raise NotImplementedError

    async def put(self, src: Source, path: str) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        pass

    async def check(self) -> str:
        """Test connection: connect, sign in and make sure the folder is there (made when
        it is not); nothing is written. What was checked, as a line."""
        await self.connect()
        try:
            return await self._check()
        finally:
            await self.close()

    async def _check(self) -> str:
        raise NotImplementedError


class _Blocking(Destination):
    """A destination of a blocking library: each call in a worker thread."""

    async def connect(self) -> None:
        await self._call(self._connect)

    async def exists(self, path: str) -> bool:
        return await self._call(self._exists, path)

    async def put(self, src: Source, path: str) -> None:
        await self._call(self._put, src, path)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(self._close)

    async def _check(self) -> str:
        return await self._call(self._check_sync)

    async def _call(self, fn: Any, *args: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args)
        except UploadError:
            raise
        except Exception as e:
            raise UploadError(_reason(e)) from e

    def _put(self, src: Source, path: str) -> None:
        folder = path.rpartition("/")[0]
        if folder:
            self._makedirs(folder)
        if not self.renames:
            self._write(src, path)
            return
        tmp = temp_name(path)
        self._write(src, tmp)
        if self._exists(path):
            raise UploadError(f"{path} exists already")
        self._rename(tmp, path)

    def _check_sync(self) -> str:
        raise NotImplementedError

    def _connect(self) -> None:
        pass

    def _close(self) -> None:
        pass

    def _exists(self, path: str) -> bool:
        raise NotImplementedError

    def _makedirs(self, folder: str) -> None:
        raise NotImplementedError

    def _write(self, src: Source, path: str) -> None:
        raise NotImplementedError

    def _rename(self, old: str, new: str) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------- folder
class FolderDestination(_Blocking):
    def _path(self, rel: str) -> str:
        base = str(self.dest.folder or "")
        return os.path.join(base, *[p for p in rel.split("/") if p])

    def _check_sync(self) -> str:
        base = str(self.dest.folder or "")
        os.makedirs(base, exist_ok=True)
        if not os.access(base, os.W_OK):
            raise UploadError(f"{base}: this computer's account of ser2netweb can't write there")
        return f"the folder {base} is there and can be written"

    def _exists(self, path: str) -> bool:
        return os.path.lexists(self._path(path))

    def _makedirs(self, folder: str) -> None:
        os.makedirs(self._path(folder), exist_ok=True)

    def _write(self, src: Source, path: str) -> None:
        fh, _size = _source(src)
        with fh, open(self._path(path), "wb") as out:
            shutil.copyfileobj(fh, out, 1024 * 1024)
            out.flush()
            with contextlib.suppress(OSError):
                os.fsync(out.fileno())

    def _rename(self, old: str, new: str) -> None:
        os.rename(self._path(old), self._path(new))   # (new was checked: not there)


# ---------------------------------------------------------------------------- FTP / FTPS
class _ReusingFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS whose data connections resume the control connection's TLS session (vsftpd's
    require_ssl_reuse and other servers refuse a data connection that doesn't)."""

    def ntransfercmd(self, cmd: str, rest: Any = None) -> tuple[socket.socket, Optional[int]]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)  # noqa: S321 - the TLS one
        if getattr(self, "_prot_p", False):
            sock: Any = self.sock
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=sock.session)
        return conn, size


class FtpDestination(_Blocking):
    def __init__(self, dest: Any, timeout: float = TIMEOUT_S) -> None:
        super().__init__(dest, timeout)
        self.ftp: Optional[ftplib.FTP] = None
        self._made: set[str] = set()

    @property
    def tls(self) -> bool:
        return self.dest.protocol == "ftps"

    def _base(self, rel: str = "") -> str:
        base = str(self.dest.folder or "").replace("\\", "/").rstrip("/")
        rel = rel.strip("/")
        if not base:
            return rel
        return f"{base}/{rel}" if rel else base

    def _connect(self) -> None:
        if not self.tls and not self.dest.plain_trusted:
            raise UploadError("plain FTP needs “I trust this network”")
        creds = _creds(self.dest)
        port = self.dest.port or 21
        ftp: ftplib.FTP
        if self.tls:
            ftp = _ReusingFTP_TLS(context=tls_context(self.dest.ca_file), timeout=self.timeout)
        else:
            ftp = ftplib.FTP(timeout=self.timeout)  # noqa: S321 - only with plain_trusted
        try:
            ftp.connect(self.dest.host, port, timeout=self.timeout)
            ftp.login(self.dest.username or "anonymous", creds.get("password", ""))
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            ftp.voidcmd("TYPE I")
        except ftplib.error_perm as e:
            with contextlib.suppress(Exception):
                ftp.close()
            raise UploadError(f"the server refused: {_reason(e)}") from e
        except BaseException:
            with contextlib.suppress(Exception):
                ftp.close()
            raise
        self.ftp = ftp

    def _close(self) -> None:
        ftp, self.ftp = self.ftp, None
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                ftp.close()

    def _f(self) -> ftplib.FTP:
        if self.ftp is None:
            self._connect()
        if self.ftp is None:
            raise UploadError("not connected")
        return self.ftp

    def _check_sync(self) -> str:
        base = self._base()
        if base:
            self._makedirs("")
            ftp = self._f()
            here = ftp.pwd()
            ftp.cwd(base)   # (there, and a folder)
            ftp.cwd(here)
        return (f"signed in to {self.dest.host}" + (" over TLS" if self.tls else "")
                + (f"; the folder {base} is there" if base else ""))

    def _exists(self, path: str) -> bool:
        ftp, full = self._f(), self._base(path)
        try:
            ftp.size(full)
            return True
        except ftplib.error_perm as e:
            if str(e)[:3] == "550":
                folder, _sep, name = full.rpartition("/")
                try:   # (a server that answers SIZE 550 for a folder, too)
                    return name in [n.rsplit("/", 1)[-1] for n in ftp.nlst(folder or ".")]
                except ftplib.error_perm:
                    return False
            raise

    def _makedirs(self, folder: str) -> None:
        full = self._base(folder)
        if not full or full in self._made:
            return
        ftp = self._f()
        parts = full.split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            if not p or p in self._made:
                continue
            try:
                ftp.mkd(p)
            except ftplib.error_perm:
                pass   # (there already; a real problem shows at STOR)
            self._made.add(p)

    def _write(self, src: Source, path: str) -> None:
        fh, _size = _source(src)
        with fh:
            self._f().storbinary(f"STOR {self._base(path)}", fh, 64 * 1024)

    def _rename(self, old: str, new: str) -> None:
        self._f().rename(self._base(old), self._base(new))


# ---------------------------------------------------------------------------- SMB
class SmbDestination(_Blocking):
    """SMB through smbprotocol's smbclient (a connection cache of its own)."""

    client: Any = None   # (tests put a stand-in here)

    def __init__(self, dest: Any, timeout: float = TIMEOUT_S) -> None:
        super().__init__(dest, timeout)
        self.cache: dict[str, Any] = {}

    def _smb(self) -> Any:
        if SmbDestination.client is not None:
            return SmbDestination.client
        import smbclient  # (the "smb" extra)

        return smbclient

    def _unc(self, rel: str = "") -> str:
        parts = [p for p in str(self.dest.folder or "").replace("/", "\\").split("\\") if p]
        parts += [p for p in rel.split("/") if p]
        return "\\\\" + self.dest.host + "\\" + "\\".join(parts)

    def _kw(self) -> dict[str, Any]:
        return {"connection_cache": self.cache, "port": self.dest.port or 445}

    def _connect(self) -> None:
        creds = _creds(self.dest)
        if not [p for p in str(self.dest.folder or "").replace("/", "\\").split("\\") if p]:
            raise UploadError("the share is missing (share/folder)")
        self._smb().register_session(self.dest.host, username=self.dest.username or None,
                                     password=creds.get("password") or None,
                                     port=self.dest.port or 445,
                                     encrypt=not self.dest.plain_trusted,
                                     connection_timeout=int(self.timeout),
                                     connection_cache=self.cache)

    def _close(self) -> None:
        with contextlib.suppress(Exception):
            self._smb().reset_connection_cache(connection_cache=self.cache)

    def _check_sync(self) -> str:
        self._smb().makedirs(self._unc(), exist_ok=True, **self._kw())
        return f"signed in to {self.dest.host}; {self._unc()} is there"

    def _exists(self, path: str) -> bool:
        return bool(self._smb().path.exists(self._unc(path), **self._kw()))

    def _makedirs(self, folder: str) -> None:
        self._smb().makedirs(self._unc(folder), exist_ok=True, **self._kw())

    def _write(self, src: Source, path: str) -> None:
        fh, _size = _source(src)
        with fh, self._smb().open_file(self._unc(path), mode="wb", **self._kw()) as out:
            shutil.copyfileobj(fh, out, 1024 * 1024)

    def _rename(self, old: str, new: str) -> None:
        self._smb().rename(self._unc(old), self._unc(new), **self._kw())


# ---------------------------------------------------------------------------- HTTP (WebDAV, S3)
class _Http(_Blocking):
    def __init__(self, dest: Any, timeout: float = TIMEOUT_S) -> None:
        super().__init__(dest, timeout)
        self.conn: Optional[http.client.HTTPConnection] = None

    def _url(self) -> urllib.parse.SplitResult:
        return urllib.parse.urlsplit(str(self.dest.url or ""))

    def _host(self) -> tuple[str, int, bool]:
        u = self._url()
        https = u.scheme == "https"
        if not https and not (u.scheme == "http" and self.dest.plain_trusted):
            raise UploadError("an http:// address needs “I trust this network”")
        return (u.hostname or "", u.port or self.dest.port or (443 if https else 80), https)

    def _connect(self) -> None:
        host, port, https = self._host()
        if https:
            self.conn = http.client.HTTPSConnection(host, port, timeout=self.timeout,
                                                    context=tls_context(self.dest.ca_file))
        else:
            self.conn = http.client.HTTPConnection(host, port, timeout=self.timeout)

    def _close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            conn.close()

    def _host_header(self) -> str:
        host, port, https = self._host()
        default = 443 if https else 80
        name = f"[{host}]" if ":" in host else host
        return name if port == default else f"{name}:{port}"

    def _request(self, method: str, path: str, headers: dict[str, str],
                 body: Optional[IO[bytes]] = None) -> tuple[int, dict[str, str], bytes]:
        for attempt in (1, 2):   # (once more on a kept-alive connection the server closed)
            if self.conn is None:
                self._connect()
            if self.conn is None:
                raise UploadError("not connected")
            try:
                if body is not None:
                    body.seek(0)
                self.conn.request(method, path, body=body, headers=headers)
                resp = self.conn.getresponse()
                data = resp.read(64 * 1024)
                while resp.read(64 * 1024):
                    pass
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                if hdrs.get("connection", "").lower() == "close":
                    self._close()
                return resp.status, hdrs, data
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                self._close()
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")


class WebDavDestination(_Http):
    def __init__(self, dest: Any, timeout: float = TIMEOUT_S) -> None:
        super().__init__(dest, timeout)
        self._made: set[str] = set()

    def _path(self, rel: str = "") -> str:
        base = self._url().path.rstrip("/")
        folder = str(self.dest.folder or "").strip("/")
        parts = [p for p in (folder + "/" + rel).split("/") if p]
        return base + "/" + "/".join(urllib.parse.quote(p, safe="") for p in parts)

    def _headers(self, more: Optional[dict[str, str]] = None) -> dict[str, str]:
        h = {"Host": self._host_header(), "User-Agent": "ser2netweb"}
        creds = _creds(self.dest)
        if self.dest.username:
            raw = f"{self.dest.username}:{creds.get('password', '')}".encode("utf-8")
            h["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        return {**h, **(more or {})}

    def _status_error(self, what: str, status: int) -> UploadError:
        why = {401: "the user name or password is wrong", 403: "not allowed",
               404: "not found", 507: "the server is out of space"}.get(status, "")
        return UploadError(f"{what}: HTTP {status}" + (f" ({why})" if why else ""))

    def _check_sync(self) -> str:
        status, _h, _b = self._request("PROPFIND", self._path("") + "/",
                                       self._headers({"Depth": "0"}))
        if status == 404:
            self._makedirs("")
            status = 207
        if status not in (200, 207):
            raise self._status_error("PROPFIND", status)
        return f"signed in to {self._host()[0]}; {self._path('') or '/'} is there"

    def _exists(self, path: str) -> bool:
        status, _h, _b = self._request("HEAD", self._path(path), self._headers())
        if status in (200, 204):
            return True
        if status == 404:
            return False
        raise self._status_error("HEAD", status)

    def _makedirs(self, folder: str) -> None:
        parts = [p for p in (str(self.dest.folder or "").strip("/") + "/" + folder).split("/") if p]
        base = self._url().path.rstrip("/")
        for i in range(1, len(parts) + 1):
            p = base + "/" + "/".join(urllib.parse.quote(x, safe="") for x in parts[:i]) + "/"
            if p in self._made:
                continue
            status, _h, _b = self._request("MKCOL", p, self._headers())
            if status not in (201, 405, 301):   # (405: there already)
                raise self._status_error("MKCOL", status)
            self._made.add(p)

    def _write(self, src: Source, path: str) -> None:
        fh, size = _source(src)
        with fh:
            status, _h, _b = self._request("PUT", self._path(path), self._headers(
                {"Content-Length": str(size), "Content-Type": "application/octet-stream"}), fh)
        if status not in (200, 201, 204):
            raise self._status_error("PUT", status)

    def _rename(self, old: str, new: str) -> None:
        u = self._url()
        dest = urllib.parse.urlunsplit((u.scheme, u.netloc, self._path(new), "", ""))
        status, _h, _b = self._request("MOVE", self._path(old), self._headers(
            {"Destination": dest, "Overwrite": "F"}))
        if status == 412:
            raise UploadError(f"{new} exists already")
        if status not in (201, 204):
            raise self._status_error("MOVE", status)


class S3Destination(_Http):
    renames = False   # (an object appears whole or not at all)

    def _base_host(self) -> str:
        return self._host_header()

    def _target(self, rel: str = "", bucket: bool = False) -> tuple[str, str]:
        """(Host header, the encoded path) of an object key under the prefix (the bucket
        itself with `bucket`)."""
        prefix = str(self.dest.folder or "").strip("/")
        key = "" if bucket else "/".join(p for p in (prefix, rel.strip("/")) if p)
        if self.dest.s3_addressing == "virtual":
            return (f"{self.dest.bucket}.{self._base_host()}",
                    "/" + sigv4.uri_encode(key) if key else "/")
        path = "/" + self.dest.bucket + ("/" + sigv4.uri_encode(key) if key else "")
        return self._base_host(), path

    def _signed(self, method: str, rel: str, payload_hash: str,
                more: Optional[dict[str, str]] = None,
                bucket: bool = False) -> tuple[str, dict[str, str]]:
        host, path = self._target(rel, bucket)
        creds = _creds(self.dest)
        base = self._url().path.rstrip("/")
        path = base + path if base else path
        headers = {"host": host, **(more or {})}
        signed = sigv4.sign(method, path, {}, headers, payload_hash, self.dest.username,
                            creds.get("secret_key", ""), self.dest.region or "us-east-1")
        return path, {("Host" if k == "host" else k): v for k, v in signed.items()}

    def _connect(self) -> None:
        host, port, https = self._host()
        if self.dest.s3_addressing == "virtual":
            host = f"{self.dest.bucket}.{host}"
        if https:
            self.conn = http.client.HTTPSConnection(host, port, timeout=self.timeout,
                                                    context=tls_context(self.dest.ca_file))
        else:
            self.conn = http.client.HTTPConnection(host, port, timeout=self.timeout)

    def _error(self, what: str, status: int, body: bytes) -> UploadError:
        code = ""
        if b"<Code>" in body:
            code = body.split(b"<Code>", 1)[1].split(b"</Code>", 1)[0].decode("utf-8", "replace")
        why = {"SignatureDoesNotMatch": "the secret key is wrong",
               "InvalidAccessKeyId": "the access key is not known",
               "NoSuchBucket": "there is no such bucket",
               "AccessDenied": "not allowed",
               "AuthorizationHeaderMalformed": "the region is wrong"}.get(code, code)
        return UploadError(f"{what}: HTTP {status}" + (f" ({why})" if why else ""))

    def _check_sync(self) -> str:
        path, headers = self._signed("HEAD", "", sigv4.EMPTY_SHA256, bucket=True)
        status, _h, body = self._request("HEAD", path, headers)
        if status != 200:
            why = {403: "the access key, secret key or region is wrong, or not allowed",
                   404: "there is no such bucket"}.get(status, "")
            raise UploadError(f"the bucket: HTTP {status}" + (f" ({why})" if why else ""))
        return f"the bucket {self.dest.bucket} answers and takes this key"

    def _exists(self, path: str) -> bool:
        p, headers = self._signed("HEAD", path, sigv4.EMPTY_SHA256)
        status, _h, body = self._request("HEAD", p, headers)
        if status == 200:
            return True
        if status in (404, 403):   # (403: a key without s3:ListBucket can't tell)
            return False
        raise self._error("HEAD", status, body)

    def _makedirs(self, folder: str) -> None:
        pass   # (no folders: the key has the "/")

    def _write(self, src: Source, path: str) -> None:
        fh, size = _source(src)
        with fh:
            digest = hashlib.sha256()
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
            p, headers = self._signed("PUT", path, digest.hexdigest(), {
                "content-length": str(size), "content-type": "application/octet-stream"})
            status, _h, body = self._request("PUT", p, headers, fh)
        if status not in (200, 201, 204):
            raise self._error("PUT", status, body)


# ---------------------------------------------------------------------------- SFTP
class SftpDestination(Destination):
    def __init__(self, dest: Any, timeout: float = TIMEOUT_S) -> None:
        super().__init__(dest, timeout)
        self.conn: Any = None
        self.sftp: Any = None
        self._made: set[str] = set()

    def _path(self, rel: str = "") -> str:
        base = str(self.dest.folder or "").replace("\\", "/").rstrip("/")
        rel = rel.strip("/")
        if not base:
            return rel or "."
        return posixpath.join(base, rel) if rel else base

    async def fetch_key(self) -> tuple[str, str]:
        """The server's host key: (OpenSSH line "ssh-ed25519 AAAA...", "SHA256:...")."""
        import asyncssh

        try:
            key = await asyncio.wait_for(asyncssh.get_server_host_key(
                self.dest.host, self.dest.port or 22, config=None), self.timeout)
        except asyncio.TimeoutError:
            raise UploadError("no answer in time") from None
        except (OSError, asyncssh.Error) as e:
            raise UploadError(_reason(e)) from e
        if key is None:
            raise UploadError("the server showed no host key")
        return key_line(key), key.get_fingerprint("sha256")

    async def connect(self) -> None:
        import asyncssh

        if not self.dest.host_key:
            line, fp = await self.fetch_key()
            raise HostKeyUnknown(line, fp)
        try:
            pinned = asyncssh.import_public_key(self.dest.host_key)
        except (asyncssh.KeyImportError, ValueError) as e:
            raise UploadError(f"the pinned host key can't be read: {e}") from e
        creds = _creds(self.dest)
        opts: dict[str, Any] = {
            "port": self.dest.port or 22, "username": self.dest.username or None,
            "known_hosts": ([pinned], [], []), "config": None, "agent_path": None,
            "client_keys": None, "password": creds.get("password") or None,
            "connect_timeout": self.timeout, "keepalive_interval": 30}
        if creds.get("ssh_key"):
            try:
                opts["client_keys"] = [asyncssh.import_private_key(
                    creds["ssh_key"], creds.get("ssh_key_passphrase") or None)]
            except (asyncssh.KeyImportError, ValueError) as e:
                raise UploadError(f"the private key can't be read: {e}") from e
        if opts["password"] is None:
            opts.pop("password")
        try:
            self.conn = await asyncio.wait_for(asyncssh.connect(self.dest.host, **opts),
                                               self.timeout + 5)
            self.sftp = await asyncio.wait_for(self.conn.start_sftp_client(), self.timeout)
        except asyncssh.HostKeyNotVerifiable:
            await self.close()
            line, fp = await self.fetch_key()
            raise HostKeyChanged(line, fp, f"the server showed another host key ({fp}) than "
                                 "the one confirmed: if it was changed on purpose, confirm "
                                 "the new one") from None
        except asyncssh.PermissionDenied as e:
            await self.close()
            raise UploadError("the server refused the user name, password or key") from e
        except asyncio.TimeoutError:
            await self.close()
            raise UploadError("no answer in time") from None
        except (OSError, asyncssh.Error) as e:
            await self.close()
            raise UploadError(_reason(e)) from e

    async def close(self) -> None:
        sftp, conn, self.sftp, self.conn = self.sftp, self.conn, None, None
        if sftp is not None:
            with contextlib.suppress(Exception):
                sftp.exit()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
                await asyncio.wait_for(conn.wait_closed(), 5)

    async def _do(self, coro: Any) -> Any:
        import asyncssh

        try:
            return await asyncio.wait_for(coro, self.timeout)
        except asyncio.TimeoutError:
            raise UploadError("no answer in time") from None
        except (OSError, asyncssh.Error) as e:
            raise UploadError(_reason(e)) from e

    async def _check(self) -> str:
        base = self._path()
        if base != ".":
            await self._makedirs("")
        return f"signed in to {self.dest.host}" + (f"; {base} is there" if base != "." else "")

    async def exists(self, path: str) -> bool:
        if self.sftp is None:
            await self.connect()
        return bool(await self._do(self.sftp.exists(self._path(path))))

    async def _makedirs(self, folder: str) -> None:
        full = self._path(folder)
        if full in self._made or full == ".":
            return
        await self._do(self.sftp.makedirs(full, exist_ok=True))
        self._made.add(full)

    async def put(self, src: Source, path: str) -> None:
        if self.sftp is None:
            await self.connect()
        folder = path.rpartition("/")[0]
        if folder or self._path() != ".":
            await self._makedirs(folder)
        tmp = self._path(temp_name(path))
        if isinstance(src, (bytes, bytearray)):
            async def write() -> None:
                async with self.sftp.open(tmp, "wb") as fh:
                    await fh.write(bytes(src))
            await self._do(write())
        else:
            await self._do_put(src, tmp)
        if await self.exists(path):
            raise UploadError(f"{path} exists already")
        await self._do(self.sftp.rename(tmp, self._path(path)))

    async def _do_put(self, local: str, remote: str) -> None:
        import asyncssh

        try:  # (a big file takes longer than one timeout: no limit, the keepalive notices)
            await self.sftp.put(local, remote)
        except (OSError, asyncssh.Error) as e:
            raise UploadError(_reason(e)) from e


def key_line(key: Any) -> str:
    """An asyncssh public key as "<type> <base64>" (no comment)."""
    text = key.export_public_key("openssh").decode("ascii").strip()
    return " ".join(text.split()[:2])


def fingerprint(line: str) -> str:
    """The SHA256:... fingerprint of an OpenSSH public key line ("" when it isn't one)."""
    parts = (line or "").split()
    if len(parts) < 2:
        return ""
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


_KINDS = {"folder": FolderDestination, "sftp": SftpDestination, "ftps": FtpDestination,
          "ftp": FtpDestination, "smb": SmbDestination, "webdav": WebDavDestination,
          "s3": S3Destination}


def open_destination(dest: Any, timeout: float = TIMEOUT_S) -> Destination:
    """The Destination of a config.ArchiveDestination (nothing connects yet)."""
    try:
        return _KINDS[dest.protocol](dest, timeout)
    except KeyError:
        raise UploadError(f"no such kind of destination: {dest.protocol}") from None


def describe(dest: Any) -> str:
    """Where a destination sends files, as one line (no secrets)."""
    p = dest.protocol
    if p == "folder":
        return str(dest.folder)
    if p in ("webdav", "s3"):
        u = urllib.parse.urlsplit(str(dest.url or ""))
        where = f"{u.scheme}://{u.netloc}{u.path}"
        if p == "s3":
            return f"{where} bucket {dest.bucket}" + (f" /{dest.folder.strip('/')}"
                                                      if dest.folder.strip("/") else "")
        return where.rstrip("/") + ("/" + dest.folder.strip("/") if dest.folder.strip("/") else "")
    who = f"{dest.username}@" if dest.username else ""
    port = f":{dest.port}" if dest.port and dest.port != default_port(p) else ""
    folder = str(dest.folder or "")
    if p == "smb":
        return f"\\\\{dest.host}\\" + folder.replace("/", "\\").strip("\\")
    return f"{p}://{who}{dest.host}{port}/" + folder.lstrip("/")


__all__ = ["PROTOCOLS", "Protocol", "UploadError", "HostKeyUnknown", "HostKeyChanged",
           "Destination", "open_destination", "unavailable", "default_port", "describe",
           "fingerprint", "key_line", "temp_name", "tls_context"]
