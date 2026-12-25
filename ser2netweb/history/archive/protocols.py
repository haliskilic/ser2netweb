"""The kinds of archive destination and how a file gets there.

    dest = open_destination(config.ArchiveDestination, salt=<this node's id>)
    await dest.connect()                      # HostKeyUnknown / HostKeyChanged / UploadError
    await dest.size("a/b.log")                # None: not there; its size (-1: unknown)
    await dest.put("/tmp/x", "a/b.log")       # (also bytes) folders made, temp name, rename
    await dest.close()                        # NameTaken when a/b.log is there already

Paths are relative to the destination's folder (its remote folder, S3 prefix, share
folder) and use "/"; a file's name must end in one of the archive's extensions (EXTENSIONS,
then ".gz", then ".sha256"). put() makes the folders a file needs, writes it under a
temporary name next to it (".<name>.<token>.part", WebDAV ".<name>.<token>.tmp": the token
is the same for every try of the same file from this node and destination, so a try after
a failure writes over its own temporary file, and two nodes never share one) and renames it into place without
replacing anything where the protocol can rename (every kind but S3, where a conditional
PUT, If-None-Match: *, keeps an object from being replaced); a name that is taken raises
NameTaken. Nothing is ever deleted or written over.

  folder   a folder of this computer: a disk, a mounted SMB / NFS share, a Windows UNC path
           (\\\\server\\share\\folder: only with "authenticate as the service account", the
           machine's own account signs in there). Files 0640, never outside the folder
           (a symbolic link that leads out is refused)
  sftp     SFTP over SSH (asyncssh, the "sftp" extra) in a thread and event loop of its own
           (keys, the SSH crypto and the reading of the file never hold up the main loop).
           The server's host key is pinned: with none pinned yet connect() raises
           HostKeyUnknown with the key and its fingerprint, for an admin to confirm;
           another key raises HostKeyChanged, and so does another one the server shows
           when a pinned RSA key can't be used (signed only with ssh-rsa, SHA-1: refused
           since asyncssh 2.25). Password or private key (OpenSSH, also with a passphrase
           through bcrypt, or PEM). No agent, no ~/.ssh/config, no GSSAPI
  ftps     FTP with explicit TLS (AUTH TLS, the data channel protected too, its TLS
           session reused as servers such as vsftpd require), the certificate verified
           against the system's CAs or the destination's CA file
  ftp      plain FTP: the password and the files cross the network in clear (only with
           the destination's "I trust this network")
  smb      SMB 2/3 (smbprotocol, the "smb" extra) with a user name and password (never the
           machine's own logon), encrypted unless the destination trusts the network
  webdav   WebDAV over HTTPS (PUT, MKCOL, MOVE without overwriting; basic authentication)
  s3       S3-compatible storage (PUT signed with AWS Signature Version 4, If-None-Match: *;
           path-style or virtual-hosted addressing)

What a server says goes into the status only as a classified reason (refused, no answer,
an FTP reply code, an HTTP status, an S3 error code), never as its own text. Blocking
libraries (ftplib, smbprotocol, http.client, file I/O) run in a worker thread of
`executor` (the archive's own threads, ArchiveManager; None: the loop's default ones);
every copy loop stops when `cancel` is set.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import ftplib
import hashlib
import http.client
import io
import os
import posixpath
import re
import socket
import ssl
import sys
import threading
import time
import typing
import urllib.parse
from concurrent.futures import Executor
from dataclasses import dataclass
from typing import IO, Any, NoReturn, Optional, Union

from . import sigv4

TIMEOUT_S = 30.0
COPY_CHUNK = 1024 * 1024
CLOSE_S = 3.0        # the longest wait for a server's goodbye (FTP QUIT, TLS's closure)
IDLE_S = 5.0         # an FTP control connection idle for so long is asked (NOOP) before use
ANSWER_MAX = 1024 * 1024   # an HTTP answer is read up to here, then its connection closed
Source = Union[str, bytes]   # a local file's path, or the bytes themselves
# the archive's file extensions (history/export.FORMATS' and the encrypted backups')
EXTENSIONS = (".log", ".csv", ".jsonl", ".pcapng", ".asc", ".trc", ".blf", ".zip",
              ".json.enc")


class Flag(typing.Protocol):
    """A cancel flag: a threading.Event, or anything with is_set()."""

    def is_set(self) -> bool: ...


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
    """A destination that can't be reached or refuses (the text says why, classified;
    never a secret, never the server's own words)."""


class NameTaken(UploadError):
    """The file's name is taken on the destination (another one is picked)."""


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
    """optional.Problem when the protocol's package can't be used (None: it can, as far as
    is known). Never imports it (a page, the status, the start): it says what an import
    said once there was one (load_protocol), else only whether the package is there."""
    p = PROTOCOLS.get(protocol)
    if p is None or not p.dist:
        return None
    key = (p.dist, p.module)
    if key in _LOADED:
        return _LOADED[key]
    import importlib.util

    from ... import optional

    try:
        found = importlib.util.find_spec(p.module) is not None
    except (ImportError, ValueError):
        found = False
    if found:
        return None
    return optional.problem(ModuleNotFoundError(f"No module named {p.module!r}",
                                                name=p.module), p.dist, p.module)


def load_protocol(protocol: str) -> Optional[Any]:
    """Import the protocol's package (the first time a destination of it is used or
    tested: blocking, call it in a thread); optional.Problem when it can't be used. Asked
    once per package (one installed later is used after a restart, as its hint says)."""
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


def allowed_name(path: str) -> bool:
    """Does a file's name end in an archive extension (then .gz, then .sha256)?"""
    name = path.rsplit("/", 1)[-1]
    for tail in (".sha256", ".gz"):
        if name.endswith(tail):
            name = name[:-len(tail)]
    return any(name.endswith(ext) and len(name) > len(ext) for ext in EXTENSIONS)


class _Reader(io.RawIOBase):
    """A file (or bytes) read by a copy loop that stops when `cancel` is set."""

    def __init__(self, fh: IO[bytes], cancel: Flag) -> None:
        super().__init__()
        self.fh, self.cancel = fh, cancel

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        if self.cancel.is_set():
            raise UploadError("stopped")
        return self.fh.read(n)

    def readinto(self, b: Any) -> int:
        data = self.read(len(b))
        b[:len(data)] = data
        return len(data)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self.fh.seek(offset, whence)

    def tell(self) -> int:
        return self.fh.tell()

    def close(self) -> None:
        self.fh.close()
        super().close()


def _source(src: Source, cancel: Optional[Flag] = None) -> tuple[IO[bytes], int]:
    if isinstance(src, (bytes, bytearray)):
        fh: IO[bytes] = io.BytesIO(bytes(src))
        size = len(src)
    else:
        fh = open(src, "rb")
        size = os.fstat(fh.fileno()).st_size
    return (_Reader(fh, cancel) if cancel is not None else fh), size  # type: ignore[return-value]


def temp_name(path: str, token: str = "", ending: str = ".part") -> str:
    folder, _sep, name = path.rpartition("/")
    return (folder + "/" if folder else "") + f".{name}" + (f".{token}" if token else "") \
        + ending


# (the archive's pages show these in their language: web/routes/archive.py, shown_reason)
FOLDER_GONE = ("the folder {0} that holds the archive is gone: is its disk or share mounted? "
               "(to begin a new one there, make the folder again)")
FOLDER_READ_ONLY = ("{0} is read-only for ser2netweb: its disk or share is mounted read-only, or "
                    "the systemd service may not write there (ReadWritePaths=)")


def _creds(dest: Any) -> dict[str, str]:
    c = getattr(dest, "credentials", None) or {}
    return {k: v for k, v in c.items() if isinstance(v, str) and v}


def tls_context(ca_file: str = "") -> ssl.SSLContext:
    """A client context that verifies the server's certificate and name (the system's CAs,
    or `ca_file` for a private CA: any certificate in it is trusted as it is, an issuing CA
    or the server's own too, on every Python alike, as engine/tls.py does)."""
    ctx = ssl.create_default_context(cafile=ca_file or None)
    if ca_file:   # (3.13 sets both by default, versions before it neither)
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


_SFTP_CODES = {2: "no such file or folder", 3: "permission denied", 4: "the server failed",
               11: "the file is there already", 14: "no space left on the server",
               15: "the server's quota is exceeded"}
# (#294) no SSH host key type in common with the server. asyncssh 2.25 no longer takes SHA-1
# RSA signatures (ssh-rsa) by default: a server with only an RSA host key that it signs only
# that way (OpenSSH before 7.2, Dropbear before 2020.79) offers ssh-rsa and no rsa-sha2-*
# (NO_HOST_KEY_TYPE); any other server without a type in common: NO_COMMON_HOST_KEY. With a
# confirmed key, SftpDestination says which type the server no longer shows (TYPE_GONE), or
# offers an RSA pin's server's other key to confirm (RSA_PIN_REFUSED, with its fingerprint:
# what the server offers is not authenticated yet, so it is said as the server's offer, with
# the warning). The archive's pages show these in their language (web/routes/archive.py:
# shown_reason)
NO_HOST_KEY_TYPE = ("no host key type in common with the server: an old server that signs "
                    "only with ssh-rsa (SHA-1) needs an update or an Ed25519 or ECDSA host key")
NO_COMMON_HOST_KEY = "no host key type in common with the server"
TYPE_GONE = "the server no longer shows a host key of the confirmed type ({0})"
RSA_PIN_REFUSED = ("the server offers the confirmed RSA key only with SHA-1 signatures, which "
                   "are refused, and shows another host key ({0}): confirm it only if that "
                   "server was given this key; compare the fingerprint with the server's own")


def _host_key_algs(e: BaseException) -> Optional[list[str]]:
    """The host key types the server offered, when asyncssh found none in common with its
    own (KeyExchangeFailed "No matching host key algorithm found, sent ... and received
    ..."); None for any other failure."""
    if type(e).__name__ != "KeyExchangeFailed" or \
            "no matching host key" not in str(e).lower():
        return None
    m = re.search(r"\breceived (\S+)", str(e))
    return [a for a in (m.group(1) if m else "").split(",") if a]


def _sha1_rsa_only(offered: list[str]) -> bool:
    """An RSA host key signed with ssh-rsa (SHA-1) only: no rsa-sha2-256 / -512."""
    return "ssh-rsa" in offered and not any(a.startswith("rsa-sha2-") for a in offered)


def reason(e: BaseException) -> str:
    """An error as one classified line for the status and the notifications: what kind of
    failure, a reply code or status, a local system error, never a server's own text."""
    if isinstance(e, UploadError):
        return str(e)
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"the server's certificate is not trusted: {e.verify_message or 'verify failed'}"
    if isinstance(e, ssl.SSLError):
        return f"TLS failed ({e.reason or type(e).__name__})"
    if isinstance(e, (socket.timeout, TimeoutError, asyncio.TimeoutError)):
        return "no answer in time"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
                      http.client.RemoteDisconnected)):
        return "the connection was closed"
    if isinstance(e, socket.gaierror):
        return "unknown host"
    if isinstance(e, ftplib.Error):
        code = str(e)[:3]
        return f"the server refused (FTP {code})" if code.isdigit() else "the server refused"
    if isinstance(e, (http.client.HTTPException, EOFError)):
        return "not the answer of the protocol expected"
    mod = type(e).__module__ or ""
    if mod.startswith("asyncssh"):
        name = type(e).__name__
        if name == "PermissionDenied":
            return "the server refused the user name, password or key"
        ssh_code: Any = getattr(e, "code", None)
        if ssh_code is not None and name.startswith("SFTP"):
            return "SFTP: " + _SFTP_CODES.get(ssh_code, f"error {ssh_code}")
        if name in ("KeyImportError", "KeyEncryptionError"):
            return f"the private key can't be read ({name})"
        if (offered := _host_key_algs(e)) is not None:
            return NO_HOST_KEY_TYPE if _sha1_rsa_only(offered) else NO_COMMON_HOST_KEY
        return f"the SSH connection failed ({name}" + (f" {ssh_code}" if ssh_code else "") + ")"
    if isinstance(e, UnicodeError) and ("idna" in str(e) or str(e).startswith("label ")):
        return "the host name is not one"
    if isinstance(e, UnicodeDecodeError):
        return "not the answer of the protocol expected"
    if isinstance(e, ValueError):
        if isinstance(e.__cause__, OSError):   # (smbprotocol: "Failed to connect to ...")
            return reason(e.__cause__)
        return "a setting of the destination can't be used"
    if isinstance(e, OSError):
        if mod.startswith("smbprotocol") or mod.startswith("smbclient"):
            status = getattr(e, "ntstatus", None)
            return f"SMB: {e.strerror or 'failed'}" + (f" (0x{status:08X})" if isinstance(
                status, int) else "")
        if e.strerror:
            return e.strerror + (f": {e.filename}" if e.filename else "")
    return type(e).__name__


class Destination:
    """See the module docstring."""

    renames = True
    temp_ending = ".part"   # of the temporary names

    def __init__(self, dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> None:
        self.dest = dest
        self.timeout = timeout
        self.salt = salt or str(getattr(dest, "id", ""))
        self.cancel: Flag = threading.Event()   # (ArchiveManager: its round's)
        self.executor: Optional[Executor] = None   # where the blocking calls run
        # (#228) the folders a folder destination may write into, and where that list is
        # set (config.archive_allowed_folders; None: any)
        self.allowed: tuple[Optional[list[str]], str] = (None, "")
        self.holds_files = False   # the folder has files of before (ArchiveManager)

    async def blocking(self, fn: Any, *args: Any) -> Any:
        """fn(*args) in a thread of `executor`, keeping the caller's context (language)."""
        import contextvars
        import functools

        ctx = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            self.executor, functools.partial(ctx.run, fn, *args))

    def token(self, path: str) -> str:
        """The temporary name's token of a file (see the module docstring)."""
        return hashlib.sha256(f"{self.salt}|{getattr(self.dest, 'id', '')}|{path}"
                              .encode("utf-8")).hexdigest()[:8]

    def temp(self, path: str) -> str:
        """The temporary name of a file."""
        return temp_name(path, self.token(path), self.temp_ending)

    async def connect(self) -> None:
        raise NotImplementedError

    async def size(self, path: str) -> Optional[int]:
        raise NotImplementedError

    async def exists(self, path: str) -> bool:
        return await self.size(path) is not None

    async def put(self, src: Source, path: str) -> None:
        raise NotImplementedError

    async def digest(self, path: str) -> Optional[str]:
        """The SHA-256 the destination keeps of a file, where it keeps one (S3's
        x-amz-meta-sha256), else None."""
        return None

    async def discard(self, path: str) -> None:
        """Remove this node's temporary file of `path` that a transfer broke off left
        behind (best effort; never anything else)."""

    async def close(self) -> None:
        pass

    async def check(self) -> str:
        """Test connection: connect, sign in and make sure the folder is there (made when
        it is not); nothing else is written. What was checked, as a line."""
        try:   # (a connect that fails is closed too: an SFTP thread, an SMB connection)
            await self.connect()
            return await self._check()
        finally:
            await self.close()

    async def _check(self) -> str:
        raise NotImplementedError

    def _checked_name(self, path: str) -> None:
        if not allowed_name(path):
            raise UploadError(f"{path.rsplit('/', 1)[-1]}: not a file name of the archive (it "
                              "must end in its format's extension)")


class _Blocking(Destination):
    """A destination of a blocking library: each call in a worker thread."""

    async def connect(self) -> None:
        await self._call(self._connect)

    async def size(self, path: str) -> Optional[int]:
        return await self._call(self._size, path)

    async def put(self, src: Source, path: str) -> None:
        self._checked_name(path)
        await self._call(self._put, src, path)

    async def close(self) -> None:
        if self.cancel.is_set():   # (stopped: no goodbye, a call under way ends now)
            with contextlib.suppress(Exception):
                self._abort()
        with contextlib.suppress(Exception):
            await self.blocking(self._close)

    async def discard(self, path: str) -> None:
        if self.renames:
            with contextlib.suppress(Exception):
                await self._call(self._remove, self.temp(path))

    async def _check(self) -> str:
        return await self._call(self._check_sync)

    async def _call(self, fn: Any, *args: Any) -> Any:
        try:
            return await self.blocking(fn, *args)
        except UploadError:
            raise
        except Exception as e:
            raise UploadError(reason(e)) from e

    def _put(self, src: Source, path: str) -> None:
        folder = path.rpartition("/")[0]
        self._makedirs(folder)
        if not self.renames:
            self._write(src, path)
            return
        tmp = self.temp(path)
        self._write(src, tmp)
        try:
            if self._size(path) is not None:
                raise NameTaken(f"{path} is there already")
            self._rename(tmp, path)
        except NameTaken:
            with contextlib.suppress(Exception):   # (ours: its token says so)
                self._remove(tmp)
            raise

    def _check_sync(self) -> str:
        raise NotImplementedError

    def _connect(self) -> None:
        pass

    def _close(self) -> None:
        pass

    def _abort(self) -> None:
        """End the connection at once, without asking the server (in the event loop: never
        waits)."""

    def _size(self, path: str) -> Optional[int]:
        raise NotImplementedError

    def _makedirs(self, folder: str) -> None:
        raise NotImplementedError

    def _write(self, src: Source, path: str) -> None:
        raise NotImplementedError

    def _rename(self, old: str, new: str) -> None:
        raise NotImplementedError

    def _remove(self, tmp: str) -> None:
        """Remove this node's own temporary file (never anything else)."""


# ---------------------------------------------------------------------------- folder
def _sync_folder(path: str) -> None:
    """A folder's entries on the disk (a name just made there survives a power cut); not on
    Windows, and best effort: a share may not take it."""
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class FolderDestination(_Blocking):
    def _base(self) -> str:
        return str(self.dest.folder or "")

    def _path(self, rel: str) -> str:
        return os.path.join(self._base(), *[p for p in rel.split("/") if p])

    def _inside(self, full: str) -> None:
        """Refuse a path whose folder leads out of the destination's folder (a link), or
        out of the folders it may use (_allowed)."""
        base = os.path.realpath(self._base())
        real = os.path.realpath(os.path.dirname(full))
        if real != base and not real.startswith(base.rstrip(os.sep) + os.sep):
            raise UploadError(f"{full}: outside the destination's folder (a link leads out)")
        self._allowed(real)

    def _allowed(self, path: str) -> None:
        """Refuse a folder outside the folders a folder destination may use (#228:
        config.archive_allowed_folders, compared resolved, now)."""
        from ...config import archive_folder_refused

        folders, source = self.allowed
        if folders is not None and (why := archive_folder_refused(path, folders, source)):
            raise UploadError(why)

    def _connect(self) -> None:
        base = self._base()
        if sys.platform == "win32" and not getattr(self.dest, "service_account", False) \
                and not re.match(r"[A-Za-z]:[\\/]", base):
            # (a UNC path, \\?\UNC\..., \\?\C:\...: Windows signs in there as this
            # computer's account)
            raise UploadError("a path that is no drive's (a UNC path) signs in as this "
                              "computer's service account: tick “authenticate as the "
                              "service account” to allow it")
        self._allowed(base)   # (before any folder is made)
        self._there()

    def _there(self) -> None:
        """Refuse a folder that had files of the archive and is gone: made again, it would
        be on the disk under a share that is not mounted, and hidden once it is."""
        base = self._base()
        if self.holds_files and not os.path.isdir(base):
            raise UploadError(FOLDER_GONE.format(base))

    def _read_only(self, path: str) -> bool:
        """Is the file system of `path` (or of the folder above it that is there) read-only
        for this process? (also what a systemd unit's ProtectSystem= makes so)"""
        if sys.platform == "win32":
            return False
        while not os.path.isdir(path) and os.path.dirname(path) != path:
            path = os.path.dirname(path)
        try:
            return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
        except OSError:
            return False

    async def _call(self, fn: Any, *args: Any) -> Any:
        try:
            return await super()._call(fn, *args)
        except UploadError as e:
            if isinstance(e.__cause__, OSError) and e.__cause__.errno == errno.EROFS:
                raise UploadError(FOLDER_READ_ONLY.format(self._base())) from e.__cause__
            raise

    def _check_sync(self) -> str:
        base = self._base()
        self._allowed(base)
        os.makedirs(base, exist_ok=True)
        if not os.access(base, os.W_OK):
            if self._read_only(base):
                raise UploadError(FOLDER_READ_ONLY.format(base))
            raise UploadError(f"{base}: this computer's account of ser2netweb can't write there")
        if sys.platform == "win32":   # (os.access says yes to every folder there)
            return (f"the folder {base} is there; whether this computer's account of "
                    "ser2netweb can write there shows at the first upload")
        return f"the folder {base} is there and can be written"

    def _size(self, path: str) -> Optional[int]:
        try:
            return os.lstat(self._path(path)).st_size
        except FileNotFoundError:
            return None

    def _makedirs(self, folder: str) -> None:
        """The folders a file needs, one level at a time below the destination's folder,
        none through a link (nothing is made outside it)."""
        import stat

        cur = self._base()
        self._allowed(cur)
        self._there()
        if not os.path.isdir(cur):   # (the folder itself: the admin's choice)
            above = [cur]
            while not os.path.isdir(above[-1]) and os.path.dirname(above[-1]) != above[-1]:
                above.append(os.path.dirname(above[-1]))
            os.makedirs(cur, exist_ok=True)
            for made in above[1:]:
                _sync_folder(made)
        self._allowed(cur)
        for part in [p for p in folder.split("/") if p]:
            self._inside(os.path.join(cur, "x"))
            cur = os.path.join(cur, part)
            try:
                os.mkdir(cur)
                _sync_folder(os.path.dirname(cur))
            except FileExistsError:
                pass
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", None) or \
                    not stat.S_ISDIR(st.st_mode):
                raise UploadError(f"{cur}: a link or a file, not a folder: the archive writes "
                                  "nothing outside the destination's folder")
        self._inside(os.path.join(cur, "x"))

    def _write(self, src: Source, path: str) -> None:
        import stat

        full = self._path(path)
        self._inside(full)
        try:   # (a temporary file of ours from a try before: a plain file, no other link)
            st = os.lstat(full)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise UploadError(f"{full}: there already, and not this node's temporary file")
            os.unlink(full)
        fh, _size = _source(src, self.cancel)
        fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NOFOLLOW", 0), 0o640)
        with fh, os.fdopen(fd, "wb") as out:
            while chunk := fh.read(COPY_CHUNK):
                out.write(chunk)
            out.flush()
            with contextlib.suppress(OSError):
                os.fsync(out.fileno())

    def _rename(self, old: str, new: str) -> None:
        src, dst = self._path(old), self._path(new)
        self._inside(dst)
        if sys.platform == "win32":   # (a rename never replaces a file on Windows)
            try:
                os.rename(src, dst)
            except FileExistsError:
                raise NameTaken(f"{new} is there already") from None
            return
        try:   # (a link never replaces a file; then the temporary name goes)
            os.link(src, dst)
        except FileExistsError:
            raise NameTaken(f"{new} is there already") from None
        except OSError:   # (no hard links there: a share, FAT)
            if os.path.lexists(dst):
                raise NameTaken(f"{new} is there already") from None
            os.rename(src, dst)
        else:
            os.unlink(src)
        _sync_folder(os.path.dirname(dst))

    def _remove(self, tmp: str) -> None:
        import stat

        full = self._path(tmp)
        self._inside(full)
        try:
            if stat.S_ISREG(os.lstat(full).st_mode):
                os.unlink(full)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------- FTP / FTPS
class _DataSocket(ssl.SSLSocket):
    """A TLS connection whose end needs no answer: RFC 5246 7.2.1 lets the side that ends it
    go on without the other's close_notify, and there are servers that close the connection
    without one or leave it open. ftplib fails there although the whole file went; whether
    the server took it is said by its reply on the control connection."""

    def unwrap(self) -> socket.socket:
        with contextlib.suppress(OSError):   # (ssl.SSLError is one)
            self.settimeout(CLOSE_S)
            return super().unwrap()
        return self


class _FTP(ftplib.FTP):
    """FTP that keeps its data connection at hand (_abort)."""
    data: Optional[socket.socket] = None

    def ntransfercmd(self, cmd: str, rest: Any = None) -> tuple[socket.socket, Optional[int]]:
        conn, size = super().ntransfercmd(cmd, rest)
        self.data = conn
        return conn, size


class _ReusingFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS whose data connections resume the control connection's TLS session (vsftpd's
    require_ssl_reuse and other servers refuse a data connection that doesn't)."""
    data: Optional[socket.socket] = None

    def ntransfercmd(self, cmd: str, rest: Any = None) -> tuple[socket.socket, Optional[int]]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)  # noqa: S321 - the TLS one
        self.data = conn   # (its handshake may wait too)
        if getattr(self, "_prot_p", False):
            sock: Any = self.sock
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=sock.session)
            self.data = conn
        return conn, size


class FtpDestination(_Blocking):
    def __init__(self, dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> None:
        super().__init__(dest, timeout, salt)
        self.ftp: Union[_FTP, _ReusingFTP_TLS, None] = None
        self._used = 0.0       # when the control connection was last used (monotonic)
        self._ascii = False    # (an NLST leaves the connection in ASCII mode)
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
        ftp: Union[_FTP, _ReusingFTP_TLS]
        if self.tls:
            context = tls_context(self.dest.ca_file)
            context.sslsocket_class = _DataSocket
            ftp = _ReusingFTP_TLS(context=context, timeout=self.timeout)
        else:
            ftp = _FTP(timeout=self.timeout)   # (only with plain_trusted)
        try:
            ftp.connect(self.dest.host, port, timeout=self.timeout)
            ftp.login(self.dest.username or "anonymous", creds.get("password", ""))
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            ftp.voidcmd("TYPE I")
        except BaseException:
            with contextlib.suppress(Exception):
                ftp.close()
            raise
        self.ftp, self._ascii, self._used = ftp, False, time.monotonic()

    def _close(self) -> None:
        ftp, self.ftp = self.ftp, None
        if ftp is not None:
            if self.cancel.is_set():
                ftp.close()
                return
            try:
                if ftp.sock is not None:   # (a server gone silent: not the whole time-out)
                    ftp.sock.settimeout(min(CLOSE_S, self.timeout))
                ftp.quit()
            except Exception:
                ftp.close()

    def _abort(self) -> None:
        ftp, self.ftp = self.ftp, None
        for sock in (ftp.data, ftp.sock) if ftp is not None else ():
            if sock is not None:
                with contextlib.suppress(OSError):   # (the thread that uses it closes it)
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def _f(self) -> ftplib.FTP:
        """The control connection: made again when it was idle and is gone (a server ends
        an idle one after some minutes, and making a big file takes longer)."""
        if self.cancel.is_set():
            raise UploadError("stopped")
        if self.ftp is not None and time.monotonic() - self._used > IDLE_S:
            try:
                self.ftp.voidcmd("NOOP")
            except (OSError, EOFError, ftplib.Error) as e:
                if not isinstance(e, ftplib.Error) or str(e)[:3] == "421":
                    self.ftp.close()   # (any other reply: it is there)
                    self.ftp = None
        if self.ftp is None:
            self._connect()
        if self.ftp is None:
            raise UploadError("not connected")
        self._used = time.monotonic()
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

    def _size(self, path: str) -> Optional[int]:
        ftp, full = self._f(), self._base(path)
        if self._ascii:   # (servers refuse SIZE in ASCII mode: 550, as if it weren't there)
            ftp.voidcmd("TYPE I")
            self._ascii = False
        try:
            return ftp.size(full)
        except ftplib.error_perm as e:
            if str(e)[:3] == "550":
                folder, _sep, name = full.rpartition("/")
                self._ascii = True
                try:   # (a server that answers SIZE 550 for a folder, too)
                    names = [n.rsplit("/", 1)[-1] for n in ftp.nlst(folder or ".")]
                except ftplib.error_perm:
                    return None
                except ftplib.error_temp as t:   # (no such folder, by RFC 959 5.4)
                    if str(t)[:3] == "450":
                        return None
                    raise
                return -1 if name in names else None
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
        fh, _size = _source(src, self.cancel)
        with fh:
            self._f().storbinary(f"STOR {self._base(path)}", fh, 64 * 1024)

    def _rename(self, old: str, new: str) -> None:
        self._f().rename(self._base(old), self._base(new))

    def _remove(self, tmp: str) -> None:
        self._f().delete(self._base(tmp))


# ---------------------------------------------------------------------------- SMB
class SmbDestination(_Blocking):
    """SMB through smbprotocol's smbclient (a connection cache of its own)."""

    client: Any = None   # (tests put a stand-in here)

    def __init__(self, dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> None:
        super().__init__(dest, timeout, salt)
        self.cache: dict[str, Any] = {}   # (smbclient's connections, by name)

    def _smb(self) -> Any:
        if SmbDestination.client is not None:
            return SmbDestination.client
        import smbclient  # (the "smb" extra)

        _no_dfs()
        return smbclient

    def _unc(self, rel: str = "") -> str:
        parts = [p for p in str(self.dest.folder or "").replace("/", "\\").split("\\") if p]
        parts += [p for p in rel.split("/") if p]
        return "\\\\" + self.dest.host + "\\" + "\\".join(parts)

    def _kw(self) -> dict[str, Any]:
        # (the account on every call: a session smbclient makes on its own never signs in
        # with this computer's)
        return {"connection_cache": self.cache, "port": self.dest.port or 445,
                "username": self.dest.username, "password": _creds(self.dest).get("password"),
                "encrypt": not self.dest.plain_trusted}

    def _connect(self) -> None:
        creds = _creds(self.dest)
        if not [p for p in str(self.dest.folder or "").replace("/", "\\").split("\\") if p]:
            raise UploadError("the share is missing (share/folder)")
        if not self.dest.username or not creds.get("password"):
            # (without them Windows would sign in with this computer's own account)
            raise UploadError("SMB needs a user name and a password")
        try:
            self._smb().register_session(self.dest.host, username=self.dest.username,
                                         password=creds["password"],
                                         port=self.dest.port or 445,
                                         encrypt=not self.dest.plain_trusted,
                                         connection_timeout=int(self.timeout),
                                         connection_cache=self.cache)
        except BaseException:   # (its connection is in the cache already: closed now)
            self._close()
            raise

    def _close(self) -> None:
        with contextlib.suppress(Exception):
            if self.cancel.is_set():
                # (without a log-off: smbprotocol waits for its answer without a limit)
                while self.cache:
                    self.cache.popitem()[1].disconnect(close=False)
                return
            self._smb().reset_connection_cache(connection_cache=self.cache)

    def _check_sync(self) -> str:
        self._smb().makedirs(self._unc(), exist_ok=True, **self._kw())
        return f"signed in to {self.dest.host}; {self._unc()} is there"

    def _size(self, path: str) -> Optional[int]:
        try:
            return int(self._smb().stat(self._unc(path), **self._kw()).st_size)
        except OSError as e:
            if isinstance(e, FileNotFoundError) or e.errno == errno.ENOENT:
                return None
            raise

    def _makedirs(self, folder: str) -> None:
        self._smb().makedirs(self._unc(folder), exist_ok=True, **self._kw())

    def _write(self, src: Source, path: str) -> None:
        fh, _size = _source(src, self.cancel)
        with fh, self._smb().open_file(self._unc(path), mode="wb", **self._kw()) as out:
            while chunk := fh.read(COPY_CHUNK):
                out.write(chunk)

    def _rename(self, old: str, new: str) -> None:
        try:
            self._smb().rename(self._unc(old), self._unc(new), **self._kw())
        except OSError as e:   # (smbprotocol's SMBOSError is no FileExistsError)
            if e.errno != errno.EEXIST:
                raise
            raise NameTaken(f"{new} is there already") from None

    def _remove(self, tmp: str) -> None:
        self._smb().remove(self._unc(tmp), **self._kw())


class DfsRefused(UploadError):
    """An SMB server answered with a DFS referral (to another server, maybe): not followed."""


_DFS_HELD = False


def _no_dfs() -> None:
    """smbclient follows a DFS referral to whatever server it names, and keeps it for every
    later path of the process: refused here, once per process, so an SMB destination only
    ever talks to its own server (and its account never goes elsewhere)."""
    global _DFS_HELD
    if _DFS_HELD:
        return
    import smbclient._io as smb_io
    import smbclient._pool as smb_pool

    def refused(*_args: Any, **_kw: Any) -> Any:
        raise DfsRefused("SMB: the share is a DFS link (to another server, maybe): ser2netweb "
                         "writes only to the server it was given; name the server and share "
                         "that hold the folder")

    if not hasattr(smb_pool, "dfs_request"):
        raise UploadError("this smbclient can't be held to one server (no DFS hook): install "
                          "the version requirements/optional.txt names")
    smb_pool.dfs_request = refused
    if hasattr(smb_io, "dfs_request"):
        smb_io.dfs_request = refused
    _DFS_HELD = True


# ---------------------------------------------------------------------------- HTTP (WebDAV, S3)
class _Http(_Blocking):
    def __init__(self, dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> None:
        super().__init__(dest, timeout, salt)
        self.conn: Optional[http.client.HTTPConnection] = None
        self.retried = False   # (the last request was sent twice: its first answer was lost)

    def _url(self) -> urllib.parse.SplitResult:
        return urllib.parse.urlsplit(str(self.dest.url or ""))

    def _url_path(self) -> str:
        """The address's path, percent-encoded (as typed, or encoded already), without a "/"
        at its end."""
        path = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", self._url().path.rstrip("/"))
        return urllib.parse.quote(path, safe="/%-._~!$&'()*+,;=:@")

    def _host(self) -> tuple[str, int, bool]:
        u = self._url()
        https = u.scheme == "https"
        if not https and not (u.scheme == "http" and self.dest.plain_trusted):
            raise UploadError("an http:// address needs “I trust this network”")
        host = u.hostname or ""
        if not host.isascii():   # (as the Host header has it)
            host = host.encode("idna").decode("ascii")
        return (host, u.port or self.dest.port or (443 if https else 80), https)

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

    def _abort(self) -> None:
        sock = getattr(self.conn, "sock", None)
        if sock is not None:
            with contextlib.suppress(OSError):   # (the thread that uses it closes it)
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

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
                data, whole = self._answer(resp)
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                if not whole or hdrs.get("connection", "").lower() == "close":
                    self._close()
                self.retried = attempt == 2
                return resp.status, hdrs, data
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
                self._close()
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def _answer(self, resp: http.client.HTTPResponse) -> tuple[bytes, bool]:
        """(An answer's first 64 KB, was it read to its end?): the rest is read too, so the
        connection stays usable, up to ANSWER_MAX and for at most the time-out."""
        data, total, end = b"", 0, time.monotonic() + self.timeout
        while chunk := resp.read1(64 * 1024):
            total += len(chunk)
            data += chunk[:max(0, 64 * 1024 - len(data))]
            if total > 64 * 1024 and self.cancel.is_set():
                raise UploadError("stopped")
            if total > ANSWER_MAX or time.monotonic() > end:
                return data, False
        resp.close()   # (the connection is free for the next request)
        return data, True

    @staticmethod
    def _length(hdrs: dict[str, str]) -> int:
        try:
            return int(hdrs.get("content-length", ""))
        except ValueError:
            return -1


class WebDavDestination(_Http):
    temp_ending = ".tmp"   # (Nextcloud from 30 on refuses names that end in .part)

    def __init__(self, dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> None:
        super().__init__(dest, timeout, salt)
        self._made: set[str] = set()

    def _path(self, rel: str = "") -> str:
        base = self._url_path()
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
        status, _h, _b = self._request("PROPFIND", self._path("").rstrip("/") + "/",
                                       self._headers({"Depth": "0"}))
        if status == 404:
            self._makedirs("")
            status = 207
        if status not in (200, 207):
            raise self._status_error("PROPFIND", status)
        return f"signed in to {self._host()[0]}; {self._path('') or '/'} is there"

    def _size(self, path: str) -> Optional[int]:
        status, hdrs, _b = self._request("HEAD", self._path(path), self._headers())
        if status in (200, 204):
            return self._length(hdrs)
        if status == 404:
            return None
        raise self._status_error("HEAD", status)

    def _makedirs(self, folder: str) -> None:
        parts = [p for p in (str(self.dest.folder or "").strip("/") + "/" + folder).split("/") if p]
        base = self._url_path()
        for i in range(1, len(parts) + 1):
            p = base + "/" + "/".join(urllib.parse.quote(x, safe="") for x in parts[:i]) + "/"
            if p in self._made:
                continue
            status, _h, _b = self._request("MKCOL", p, self._headers())
            if status not in (201, 405, 301):   # (405: there already)
                raise self._status_error("MKCOL", status)
            self._made.add(p)

    def _write(self, src: Source, path: str) -> None:
        fh, size = _source(src, self.cancel)
        with fh:
            status, _h, _b = self._request("PUT", self._path(path), self._headers(
                {"Content-Length": str(size), "Content-Type": "application/octet-stream"}), fh)
        if status not in (200, 201, 204):
            raise self._status_error("PUT", status)

    def _rename(self, old: str, new: str) -> None:
        dest = f"{self._url().scheme}://{self._host_header()}{self._path(new)}"
        status, _h, _b = self._request("MOVE", self._path(old), self._headers(
            {"Destination": dest, "Overwrite": "F"}))
        if status in (412, 404) and self.retried and self._size(old) is None and \
                self._size(new) is not None:
            return   # (the first MOVE went, its answer was lost: the file is in place)
        if status == 412:
            raise NameTaken(f"{new} is there already")
        if status not in (201, 204):
            raise self._status_error("MOVE", status)

    def _remove(self, tmp: str) -> None:
        self._request("DELETE", self._path(tmp), self._headers())

    async def discard(self, path: str) -> None:
        await super().discard(path)
        with contextlib.suppress(Exception):   # (one of a version before 3.13)
            await self._call(self._remove, temp_name(path, self.token(path)))


_S3_CODE = re.compile(r"[A-Za-z]{1,64}")


class S3Destination(_Http):
    """S3: no rename (an object appears whole or not at all); every PUT is conditional
    (If-None-Match: *), so an object is never replaced, also with a key that may not read
    (HEAD answers 403 then, which counts as "not there")."""

    renames = False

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
                more: Optional[dict[str, str]] = None, bucket: bool = False,
                query: Optional[dict[str, str]] = None) -> tuple[str, dict[str, str]]:
        host, path = self._target(rel, bucket)
        creds = _creds(self.dest)
        base = self._url_path()
        path = base + path if base else path
        headers = {"host": host, **(more or {})}
        signed = sigv4.sign(method, path, query or {}, headers, payload_hash, self.dest.username,
                            creds.get("secret_key", ""), self.dest.region or "us-east-1")
        if query:
            path += "?" + urllib.parse.urlencode(query)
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
               "AuthorizationHeaderMalformed": "the region is wrong"}.get(code)
        if why is None:
            why = code if _S3_CODE.fullmatch(code) else ""
        return UploadError(f"{what}: HTTP {status}" + (f" ({why})" if why else ""))

    def _check_sync(self) -> str:
        path, headers = self._signed("HEAD", "", sigv4.EMPTY_SHA256, bucket=True)
        status, _h, _body = self._request("HEAD", path, headers)
        if status == 403:
            # (a HEAD's answer has no error code. A key that may only write signs right and
            # may not list: AccessDenied, not a wrong key)
            path, headers = self._signed("GET", "", sigv4.EMPTY_SHA256, bucket=True,
                                         query={"list-type": "2", "max-keys": "0"})
            _status, _h, body = self._request("GET", path, headers)
            if b"<Code>AccessDenied</Code>" in body:
                return (f"the bucket {self.dest.bucket} answers and knows this key, which may "
                        "not list it: whether it may write shows at the first upload")
        if status != 200:
            why = {403: "the access key, secret key or region is wrong, or not allowed",
                   404: "there is no such bucket"}.get(status, "")
            raise UploadError(f"the bucket: HTTP {status}" + (f" ({why})" if why else ""))
        return f"the bucket {self.dest.bucket} answers and takes this key"

    def _size(self, path: str) -> Optional[int]:
        p, headers = self._signed("HEAD", path, sigv4.EMPTY_SHA256)
        status, hdrs, body = self._request("HEAD", p, headers)
        if status == 200:
            return self._length(hdrs)
        if status in (404, 403):   # (403: a key without s3:GetObject can't tell)
            return None
        raise self._error("HEAD", status, body)

    def _makedirs(self, folder: str) -> None:
        pass   # (no folders: the key has the "/")

    def _write(self, src: Source, path: str) -> None:
        fh, size = _source(src, self.cancel)
        with fh:
            digest = hashlib.sha256()
            while chunk := fh.read(COPY_CHUNK):
                digest.update(chunk)
            p, headers = self._signed("PUT", path, digest.hexdigest(), {
                "content-length": str(size), "content-type": "application/octet-stream",
                "if-none-match": "*", "x-amz-meta-sha256": digest.hexdigest()})
            status, _h, body = self._request("PUT", p, headers, fh)
        if status == 412 and self._ours(path, digest.hexdigest()):
            return   # (ours: a PUT whose answer was lost, sent again)
        if status == 412:
            raise NameTaken(f"{path} is there already")
        if status not in (200, 201, 204):
            raise self._error("PUT", status, body)

    async def digest(self, path: str) -> Optional[str]:
        return await self._call(self._digest, path)

    def _digest(self, path: str) -> Optional[str]:
        p, headers = self._signed("HEAD", path, sigv4.EMPTY_SHA256)
        status, hdrs, _body = self._request("HEAD", p, headers)
        return (hdrs.get("x-amz-meta-sha256") or "").lower() or None if status == 200 \
            else None

    def _ours(self, path: str, sha256: str) -> bool:
        """Is the object at `path` this very file (its x-amz-meta-sha256)? False when it
        can't be told (a key that may not read: then the file goes under another name, a
        duplicate rather than a gap)."""
        p, headers = self._signed("HEAD", path, sigv4.EMPTY_SHA256)
        status, hdrs, _body = self._request("HEAD", p, headers)
        return status == 200 and hdrs.get("x-amz-meta-sha256", "").lower() == sha256


# ---------------------------------------------------------------------------- SFTP
class _SshLoop:
    """A thread with an event loop of its own, where all of one SFTP destination's
    asyncssh work runs (the main loop only waits for its results)."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="archive-sftp", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()
        self.loop.close()

    async def run(self, coro: Any) -> Any:
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))

    def stop(self) -> None:
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)


def _changed(fp: str) -> str:
    return (f"the server showed another host key ({fp}) than the one confirmed: if it was "
            "changed on purpose, confirm the new one")


class SftpDestination(Destination):
    """SFTP; every asyncssh call in an _SshLoop (see the module docstring)."""

    def __init__(self, dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> None:
        super().__init__(dest, timeout, salt)
        self.conn: Any = None
        self.sftp: Any = None
        self._made: set[str] = set()
        self._ssh: Optional[_SshLoop] = None

    def _path(self, rel: str = "") -> str:
        base = str(self.dest.folder or "").replace("\\", "/").rstrip("/")
        rel = rel.strip("/")
        if not base:
            return rel or "."
        return posixpath.join(base, rel) if rel else base

    async def _in_ssh(self, coro: Any) -> Any:
        if self._ssh is None:
            self._ssh = _SshLoop()
        return await self._ssh.run(coro)

    async def fetch_key(self) -> tuple[str, str]:
        """The server's host key: (OpenSSH line "ssh-ed25519 AAAA...", "SHA256:...")."""
        return await self._in_ssh(self._fetch_key())

    async def _fetch_key(self) -> tuple[str, str]:
        import asyncssh

        try:
            key = await asyncio.wait_for(asyncssh.get_server_host_key(
                self.dest.host, self.dest.port or 22, config=None), self.timeout)
        except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
            raise UploadError(reason(e)) from e
        if key is None:
            raise UploadError("the server showed no host key")
        return key_line(key), key.get_fingerprint("sha256")

    async def connect(self) -> None:
        await self._in_ssh(self._connect())

    async def _connect(self) -> None:
        import asyncssh

        if not self.dest.username:
            raise UploadError("SFTP needs a user name")
        if not self.dest.host_key:
            line, fp = await self._fetch_key()
            raise HostKeyUnknown(line, fp)
        try:
            pinned = asyncssh.import_public_key(self.dest.host_key)
        except (asyncssh.KeyImportError, ValueError) as e:
            raise UploadError(f"the pinned host key can't be read ({type(e).__name__})") from e
        creds = _creds(self.dest)
        opts: dict[str, Any] = {
            "port": self.dest.port or 22, "username": self.dest.username or None,
            "known_hosts": ([pinned], [], []), "config": None, "agent_path": None,
            "client_keys": None, "password": creds.get("password") or None,
            "connect_timeout": self.timeout, "keepalive_interval": 30,
            "gss_auth": False, "gss_kex": False, "x509_trusted_certs": None}
        if creds.get("ssh_key"):
            try:
                opts["client_keys"] = [asyncssh.import_private_key(
                    creds["ssh_key"], creds.get("ssh_key_passphrase") or None)]
            except asyncssh.KeyEncryptionError as e:
                raise UploadError("the private key can't be decrypted: its passphrase is "
                                  "wrong, or an encrypted OpenSSH key without bcrypt "
                                  f"installed ({type(e).__name__})") from e
            except (asyncssh.KeyImportError, ValueError) as e:
                raise UploadError(f"the private key can't be read ({type(e).__name__})") from e
        if opts["password"] is None:
            opts.pop("password")
        try:
            self.conn = await asyncio.wait_for(asyncssh.connect(self.dest.host, **opts),
                                               self.timeout + 5)
            self.sftp = await asyncio.wait_for(self.conn.start_sftp_client(), self.timeout)
        except asyncssh.HostKeyNotVerifiable:
            await self._close()
            line, fp = await self._fetch_key()
            raise HostKeyChanged(line, fp, _changed(fp)) from None
        except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
            await self._close()
            offered = _host_key_algs(e)
            if offered is None:
                raise UploadError(reason(e)) from e
            await self._no_pinned_type(pinned, offered, e)

    async def _no_pinned_type(self, pinned: Any, offered: list[str],
                              e: BaseException) -> NoReturn:
        """(#294) The server shows no host key of the confirmed key's type that is taken.
        An Ed25519 / ECDSA key confirmed: said, nothing offered. An RSA key confirmed (its
        server signs it only with ssh-rsa, SHA-1, refused since asyncssh 2.25, or shows it
        no more): another host key the server shows now (an old server given an Ed25519
        key) is offered to confirm, as a changed key; none, or the same: said."""
        alg = pinned.get_algorithm()
        sha1 = alg == "ssh-rsa" and _sha1_rsa_only(offered)
        why = NO_HOST_KEY_TYPE if sha1 else TYPE_GONE.format(alg)
        if alg != "ssh-rsa":
            raise UploadError(why) from e
        try:
            line, fp = await self._fetch_key()
        except UploadError:
            raise UploadError(why) from e
        if line == key_line(pinned):
            raise UploadError(why) from e
        raise HostKeyChanged(line, fp, RSA_PIN_REFUSED.format(fp) if sha1 else _changed(fp)) \
            from None

    async def close(self) -> None:
        ssh, self._ssh = self._ssh, None
        if ssh is None:
            return
        with contextlib.suppress(Exception):
            await ssh.run(self._close())
        await self.blocking(ssh.stop)

    async def _close(self) -> None:
        sftp, conn, self.sftp, self.conn = self.sftp, self.conn, None, None
        if sftp is not None:
            with contextlib.suppress(Exception):
                sftp.exit()
        if conn is not None:
            with contextlib.suppress(Exception):
                if self.cancel.is_set():   # (stopped: without waiting for the server)
                    conn.abort()
                else:
                    conn.close()
                await asyncio.wait_for(conn.wait_closed(), 5)

    async def _do(self, coro: Any, timeout: Optional[float] = None) -> Any:
        import asyncssh

        try:
            return await asyncio.wait_for(coro, timeout or self.timeout)
        except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
            raise UploadError(reason(e)) from e

    async def _check(self) -> str:
        return await self._in_ssh(self._check_ssh())

    async def _check_ssh(self) -> str:
        base = self._path()
        if base != ".":
            await self._makedirs(base)
        return f"signed in to {self.dest.host}" + (f"; {base} is there" if base != "." else "")

    async def size(self, path: str) -> Optional[int]:
        return await self._in_ssh(self._size(path))

    async def _size(self, path: str) -> Optional[int]:
        import asyncssh

        if self.sftp is None:
            await self._connect()
        try:
            attrs = await asyncio.wait_for(self.sftp.stat(self._path(path)), self.timeout)
        except asyncssh.SFTPNoSuchFile:
            return None
        except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
            raise UploadError(reason(e)) from e
        return attrs.size if attrs.size is not None else -1

    async def _makedirs(self, full: str) -> None:
        if full in self._made or full == ".":
            return
        await self._do(self.sftp.makedirs(full, exist_ok=True))
        self._made.add(full)

    async def put(self, src: Source, path: str) -> None:
        self._checked_name(path)
        await self._in_ssh(self._put(src, path))

    async def discard(self, path: str) -> None:
        async def remove() -> None:
            if self.sftp is None:
                await self._connect()
            await asyncio.wait_for(self.sftp.remove(self._path(self.temp(path))),
                                   self.timeout)
        with contextlib.suppress(Exception):
            await self._in_ssh(remove())

    async def _put(self, src: Source, path: str) -> None:
        import asyncssh

        if self.sftp is None:
            await self._connect()
        folder = path.rpartition("/")[0]
        await self._makedirs(self._path(folder))
        tmp = self._path(self.temp(path))
        cancel = self.cancel

        def progress(_src: Any, _dst: Any, _done: int, _total: int) -> None:
            if cancel.is_set():
                raise UploadError("stopped")

        if isinstance(src, (bytes, bytearray)):
            async def write() -> None:
                async with self.sftp.open(tmp, "wb") as fh:
                    await fh.write(bytes(src))
            await self._do(write())
        else:
            try:   # (a big file takes longer than one timeout: the keepalive notices)
                await self.sftp.put(src, tmp, progress_handler=progress)
            except UploadError:
                raise
            except (OSError, asyncssh.Error) as e:
                raise UploadError(reason(e)) from e
        try:
            if await self._size(path) is not None:
                raise NameTaken(f"{path} is there already")
            try:   # (SFTP's rename never replaces a file)
                await asyncio.wait_for(self.sftp.rename(tmp, self._path(path)), self.timeout)
            except asyncssh.SFTPFailure:
                if await self._size(path) is not None:
                    raise NameTaken(f"{path} is there already") from None
                raise UploadError("SFTP: the rename failed") from None
            except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
                raise UploadError(reason(e)) from e
        except NameTaken:
            with contextlib.suppress(Exception):   # (our temporary file: its token says so)
                await asyncio.wait_for(self.sftp.remove(tmp), self.timeout)
            raise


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


def open_destination(dest: Any, timeout: float = TIMEOUT_S, salt: str = "") -> Destination:
    """The Destination of a config.ArchiveDestination (nothing connects yet); `salt`:
    this node's id, for the temporary names."""
    try:
        return _KINDS[dest.protocol](dest, timeout, salt)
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


__all__ = ["PROTOCOLS", "Protocol", "UploadError", "NameTaken", "HostKeyUnknown",
           "HostKeyChanged", "Destination", "open_destination", "unavailable", "default_port",
           "describe", "fingerprint", "key_line", "temp_name", "tls_context", "reason",
           "allowed_name", "EXTENSIONS"]
