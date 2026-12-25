"""HTTP(S) requests of the update check, with the standard library (urllib).

Every request says only User-Agent: ser2netweb (no version, no id of this node) and what it
asks for; the proxy of the environment (HTTPS_PROXY / HTTP_PROXY / NO_PROXY) is used, as
urllib does. Each one has a timeout and a size limit, and a redirect from https:// to
http:// is refused. Blocking: the service runs these off the event loop.
"""
from __future__ import annotations

import dataclasses
import hashlib
import http.client
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from typing import Callable, Optional

from . import USER_AGENT

TIMEOUT_S = 15.0           # each connect / read
DEADLINE_S = 60.0          # a whole answer of the check (a manifest, an API answer)
_CHUNK = 64 * 1024


class FetchError(Exception):
    """A request that got no usable answer. `status`: the HTTP status, if there was one;
    `retry_at`: when the server said to ask again (epoch seconds; a rate limit)."""

    def __init__(self, text: str, status: Optional[int] = None,
                 retry_at: Optional[float] = None) -> None:
        super().__init__(text)
        self.status = status
        self.retry_at = retry_at


@dataclasses.dataclass
class Fetched:
    status: int          # 200, or 304 (Not Modified: the If-None-Match ETag still holds)
    body: bytes
    etag: str
    headers: Message


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows redirects (GitHub sends a release file's download elsewhere), never from
    https:// to anything else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url).scheme.lower()
        new = urllib.parse.urlsplit(newurl).scheme.lower()
        if new not in ("http", "https") or (old == "https" and new != "https"):
            raise urllib.error.HTTPError(req.full_url, code,
                                         f"redirect to {new}:// refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_Redirects())


def retry_at(headers: Optional[Message], now: Optional[float] = None) -> Optional[float]:
    """When a refused request may be made again, by its answer's headers: Retry-After
    (seconds), or GitHub's X-RateLimit-Reset (epoch seconds) once X-RateLimit-Remaining is
    0. None when they don't say."""
    if headers is None:
        return None
    now = time.time() if now is None else now
    after = (headers.get("Retry-After") or "").strip()
    if after.isdigit():
        return now + min(int(after), 86400)
    if (headers.get("X-RateLimit-Remaining") or "").strip() == "0":
        reset = (headers.get("X-RateLimit-Reset") or "").strip()
        if reset.isdigit():
            return min(float(reset), now + 86400)
    return None


def reason(e: BaseException) -> str:
    """A short English text for a failed request."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        if not isinstance(e.reason, BaseException):
            return str(e.reason)
        e = e.reason
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"certificate not accepted: {e.verify_message or e}"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timed out"
    if isinstance(e, socket.gaierror):
        return "the name could not be resolved"
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    return str(e) or type(e).__name__


def file_address(base: str, name: str) -> str:
    """The address of the file `name` in the folder of a web server an admin gave as `base`:
    the name goes behind the path (a query stays behind it, a fragment goes), and letters
    outside ASCII are written as a request needs them (the path and the query in percent
    encoding, what is encoded already as it is; a host name as IDNA)."""
    try:
        u = urllib.parse.urlsplit(base)
        user, at, rest = u.netloc.rpartition("@")
        host, colon, port = rest.partition(":")
        if not host.isascii():   # (the name alone: a port is no part of its last label)
            rest = host.encode("idna").decode("ascii") + colon + port
        host = urllib.parse.quote(user, safe="%:!$&'()*+,;=~") + at + rest
    except ValueError:   # (UnicodeError too: not an address; the request says so)
        return base.rstrip("/") + "/" + urllib.parse.quote(name, safe="")
    path = u.path if u.path.endswith("/") else u.path + "/"
    keep = "/%:@!$&'()*+,;=~"
    return urllib.parse.urlunsplit((
        u.scheme, host, urllib.parse.quote(path, safe=keep) + urllib.parse.quote(name, safe=""),
        urllib.parse.quote(u.query, safe=keep + "?"), ""))


def _socket_of(resp: object) -> Optional[socket.socket]:
    """The socket an answer is read from (None once it was read to its end)."""
    raw = getattr(getattr(resp, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    return sock if hasattr(sock, "settimeout") else None


def _length(resp: http.client.HTTPResponse) -> Optional[int]:
    """How many bytes an answer says its body has (None: it does not say)."""
    length = (resp.headers.get("Content-Length") or "").strip()
    if getattr(resp, "chunked", False) or not (length.isascii() and length.isdigit()):
        return None
    return int(length[:18])


def _request(url: str, headers: Optional[dict[str, str]] = None) -> urllib.request.Request:
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise FetchError(f"not an http(s) address: {url}")
    return urllib.request.Request(  # noqa: S310 (http(s) only, checked above)
        url, headers={"User-Agent": USER_AGENT, **(headers or {})})


def _open(req: urllib.request.Request, timeout: float):
    try:
        return _opener().open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return e
        e.close()
        raise FetchError(f"HTTP {e.code}", status=e.code, retry_at=retry_at(e.headers)) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        raise FetchError(reason(e)) from None


def fetch(url: str, *, max_bytes: int, timeout: float = TIMEOUT_S,
          deadline: float = DEADLINE_S, etag: str = "",
          headers: Optional[dict[str, str]] = None) -> Fetched:
    """GET `url`: its body (at most `max_bytes`, else FetchError), within `deadline`
    seconds in all, also when it comes a few bytes at a time; one that ends before the length
    it says is no answer. With `etag`, a 304 answer (Fetched.status 304, no body) when it still
    holds. Raises FetchError."""
    req = _request(url, headers)
    if etag:
        req.add_header("If-None-Match", etag)
    end = time.monotonic() + deadline
    resp = _open(req, min(timeout, max(deadline, 0.01)))
    with resp:
        status = getattr(resp, "status", None) or resp.getcode()
        if status == 304:
            return Fetched(304, b"", etag, resp.headers)
        length = _length(resp)
        if length is not None and length > max_bytes:
            raise FetchError(f"the answer is larger than {max_bytes} bytes")
        parts, got = [], 0
        try:
            while length is None or got < length:
                left = end - time.monotonic()
                if left <= 0:
                    raise FetchError("timed out")
                if (sock := _socket_of(resp)) is not None:
                    sock.settimeout(min(timeout, left))
                # (read1: what came, at once; read(n) waits until n bytes are there)
                chunk = resp.read1(min(_CHUNK, max_bytes + 1 - got))
                if not chunk:
                    break
                parts.append(chunk)
                got += len(chunk)
                if got > max_bytes:
                    raise FetchError(f"the answer is larger than {max_bytes} bytes")
        except (OSError, http.client.HTTPException) as e:
            raise FetchError(reason(e)) from None
        if length is not None and got < length:
            raise FetchError(f"the answer was cut off: {got} of {length} bytes came")
        return Fetched(status, b"".join(parts), (resp.headers.get("ETag") or "").strip(),
                       resp.headers)


def download(url: str, path: str, *, size: int, sha256: str, timeout: float = TIMEOUT_S,
             progress: Optional[Callable[[int], None]] = None) -> None:
    """Download `url` to `path` when it is exactly `size` bytes with that SHA-256: written to
    <path>.part first and renamed only once both are right (else removed, FetchError).
    `progress(bytes so far)` is called for each piece as it comes: what it raises ends the
    download."""
    req = _request(url)
    part = path + ".part"
    h, got = hashlib.sha256(), 0
    try:
        _remove(part)   # (one left by a download that was cut off; a link is not followed)
        resp = _open(req, timeout)
        with resp, open(part, "xb") as fh:
            if (getattr(resp, "status", None) or resp.getcode()) != 200:
                raise FetchError(f"HTTP {resp.getcode()}")
            length = _length(resp)
            while length is None or got < length:
                chunk = resp.read1(min(_CHUNK, size + 1 - got))   # (what came, at once)
                if not chunk:
                    break
                got += len(chunk)
                if got > size:
                    raise FetchError(f"larger than the {size} bytes the manifest says")
                h.update(chunk)
                fh.write(chunk)
                if progress is not None:
                    progress(got)
            fh.flush()
            os.fsync(fh.fileno())
        if got != size:
            raise FetchError(f"{got} bytes, the manifest says {size}")
        if h.hexdigest() != sha256:
            raise FetchError(f"SHA-256 {h.hexdigest()}, the manifest says {sha256}")
        os.replace(part, path)
    except (OSError, http.client.HTTPException) as e:
        _remove(part)
        raise FetchError(reason(e)) from None
    except BaseException:
        _remove(part)
        raise


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
