"""The requests of the Fleet updates page (ser2netweb/updates/fleet.py) to other ser2netweb
nodes: their REST API with the token this node keeps for them, the probe of a node being
added, and the subnet scan. Standard library only.

What goes out, and where:
  * only to an address an admin entered (a remote node's, or one they are adding) or to the
    addresses of a scan an admin started; a direct connection, never through a proxy of
    the environment (as the cluster's requests: the page is about the LAN);
  * https:// - the certificate the node presents is compared with the fingerprint an admin
    confirmed (FleetNode.tls_sha256, SHA-256 of the DER) before anything is sent; one
    that differs is taken only when a CA this system trusts issued it for the address's
    host name, else the request is refused (NodeError "tls-changed", or "tls-unconfirmed"
    while none was confirmed) and the token is never sent;
  * http:// - only for a node an admin ticked "I trust this network" for (the token
    crosses the network in clear), else nothing is sent ("plain-http");
  * no redirect is followed (an answer 3xx is an error: the node's address is what an
    admin entered); every answer is read up to a limit; every request has short timeouts
    and a deadline for the whole of it (DEADLINE_S: a node that answers a byte at a time
    can't hold a worker for longer; the scan's probes PROBE_DEADLINE_S);
  * the request says User-Agent: ser2netweb, and Authorization: Bearer <token> only to the
    node the token is for.
Blocking (http.client and ssl): the page's code runs these in worker threads, except
scan(), which is a coroutine with at most SCAN_PARALLEL connections at a time.
"""
from __future__ import annotations

import asyncio
import dataclasses
import email.utils
import hashlib
import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any, Optional

from ..engine.sockopts import end_reads
from . import USER_AGENT

TIMEOUT_S = 6.0                 # connect / each read of a node's REST call
DEADLINE_S = 20.0               # a node's REST call as a whole, at most
CHECK_S = 90.0                  # ... one that has the node ask its update sources first
REPLY_MAX = 1024 * 1024         # a node's REST answer, at most
PROBE_TIMEOUT_S = 1.5           # the scan: connect / TLS handshake / answer, each
PROBE_DEADLINE_S = 4.0          # the scan: one probe's request and answer as a whole
PROBE_REPLY_MAX = 8192          # the scan: GET /api/v1/health's answer, at most
_CHUNK = 64 * 1024
SCAN_PARALLEL = 32              # the scan: connections at a time
SCAN_ADDRESSES_MAX = 256        # a /24 (IPv4) or a /120 (IPv6), at most
SCAN_PORTS_MAX = 4
SCAN_PORTS_DEFAULT = (8080, 8443, 443)   # ser2netweb's default port, the usual TLS ones
HEALTH_PATH = "/api/v1/health"

# NodeError codes
CODES = ("unreachable", "plain-http", "tls-unconfirmed", "tls-changed", "redirect",
         "too-large", "not-ser2netweb", "token-refused", "http")


class NodeError(Exception):
    """A request that got no usable answer. `code` (CODES); `status`: the HTTP status, if
    there was one; `fingerprint`: the SHA-256 of the certificate the node presented (hex,
    "" over http:// or before the handshake); `ca_valid`: that certificate was issued for
    the host name by a CA this system trusts."""

    def __init__(self, code: str, text: str, *, status: Optional[int] = None,
                 fingerprint: str = "", ca_valid: bool = False) -> None:
        super().__init__(text)
        self.code = code
        self.status = status
        self.fingerprint = fingerprint
        self.ca_valid = ca_valid


@dataclasses.dataclass
class Reply:
    status: int
    data: Any                    # the JSON answer (None when it is not JSON)
    date: Optional[float]        # the node's clock (its Date header), epoch seconds
    fingerprint: str             # its certificate's SHA-256 ("" over http://)
    tls: str                     # "pinned", "ca" (issued by a trusted CA), "" (http://)
    headers: dict[str, str] = dataclasses.field(default_factory=dict)   # (lower-case
    # names: Content-Type and Content-Disposition, what a HEAD of a download answers)


@dataclasses.dataclass
class Where:
    """A node's address, split: scheme, host, port, the path its routes are under."""
    scheme: str
    host: str
    port: int
    base: str

    @property
    def https(self) -> bool:
        return self.scheme == "https"


def where(url: str) -> Where:
    """The parts of a node's address (config.fleet_url_problem() said it is usable).
    Raises NodeError("unreachable") for one that is not."""
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port, parts = None, None, None
    if parts is None or not host or parts.scheme.lower() not in ("http", "https"):
        raise NodeError("unreachable", f"not an http(s) address: {url[:200]}")
    problem = _unsendable(host, parts.path)
    if problem:
        raise NodeError("unreachable", f"not an address that can be asked ({problem}): "
                        f"{url[:200]}")
    scheme = parts.scheme.lower()
    return Where(scheme, host, port or (443 if scheme == "https" else 80),
                 parts.path.rstrip("/"))


def _unsendable(host: str, path: str) -> str:
    """Why no request can be made to this host and path ("" when one can): what the name
    lookup and http.client refuse with an error that is no OSError."""
    if any(ord(c) <= 32 or ord(c) == 127 for c in host + path):
        return "a space or a control character in it"
    try:
        host.encode("idna")
    except UnicodeError:
        return "a part of the host name is empty, longer than 63 characters or has a " \
               "character no name can have"
    if not path.isascii():
        return "its path has other than ASCII characters: write them percent-encoded"
    return ""


def _no_check() -> ssl.SSLContext:
    """TLS without a certificate check: the fingerprint is compared instead."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _ca_check() -> ssl.SSLContext:
    """TLS with the certificate checked against this system's CAs and the host name."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _sha256(sock: Any) -> str:
    der = sock.getpeercert(binary_form=True) if sock is not None else None
    return hashlib.sha256(der).hexdigest() if der else ""


def _connect(w: Where, pin: str, timeout: float) -> tuple[http.client.HTTPConnection, str, str]:
    """A connection to the node whose certificate is the one pinned, or one a trusted CA
    issued for its host name: (connection, fingerprint, "pinned" / "ca"). Raises
    NodeError ("unreachable", "tls-changed", "tls-unconfirmed")."""
    conn = http.client.HTTPSConnection(w.host, w.port, timeout=timeout, context=_no_check())
    try:
        conn.connect()
    except (OSError, ssl.SSLError) as e:
        conn.close()
        raise NodeError("unreachable", _reason(e)) from None
    seen = _sha256(conn.sock)
    if pin and seen == pin:
        return conn, seen, "pinned"
    conn.close()
    # not the certificate confirmed: one a CA this system trusts issued for the name will do
    verified = http.client.HTTPSConnection(w.host, w.port, timeout=timeout, context=_ca_check())
    try:
        verified.connect()
    except ssl.SSLError:
        verified.close()
        if pin:
            raise NodeError("tls-changed", "the node presents another certificate than the "
                            "one confirmed: confirm its new fingerprint", fingerprint=seen) \
                from None
        raise NodeError("tls-unconfirmed", "the node's certificate is not confirmed yet",
                        fingerprint=seen) from None
    except OSError as e:
        verified.close()
        raise NodeError("unreachable", _reason(e)) from None
    return verified, _sha256(verified.sock), "ca"


class _Deadline:
    """Ends a request that is not done by its deadline: its connection's socket is shut
    down for reading (from a timer thread: sockopts.end_reads), which makes the read under
    way end at once on POSIX; and each wait for the node is no longer than the time left
    (until()), which ends it on Windows too, where a read already waiting does not end
    when its socket is shut down."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds
        self.fired = False
        self._sock: Any = None
        self._timer = threading.Timer(max(0.0, seconds), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, conn: http.client.HTTPConnection) -> None:
        # (its socket itself, kept: http.client hands it to an answer that closes the
        # connection - HTTP/1.0, "Connection: close" - and sets conn.sock to None then)
        self._sock = getattr(conn, "sock", None) or self._sock
        if self.fired:
            self._fire()

    def until(self, timeout: float) -> None:
        """The next wait for the node: at most `timeout`, and not (much) past the deadline -
        a little after it, so that a wait it ends finds it passed (call(): "no whole
        answer within ...")."""
        if self._sock is not None:
            try:
                self._sock.settimeout(max(0.01, min(timeout, self.left() + 0.1)))
            except OSError:   # (closed: the answer was read to its end)
                pass

    def _fire(self) -> None:
        self.fired = True
        end_reads(self._sock)

    def left(self) -> float:
        return self.end - time.monotonic()

    def cancel(self) -> None:
        self._timer.cancel()


def _reason(e: BaseException) -> str:
    """A short English text for a failed connection."""
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"certificate not accepted: {e.verify_message or e}"
    if isinstance(e, ssl.SSLError):
        return f"TLS failed: {e.reason or e}"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timed out"
    if isinstance(e, socket.gaierror):
        return "the name could not be resolved"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    return str(e) or type(e).__name__


def _extra(headers: Optional[dict[str, str]]) -> dict[str, str]:
    """The caller's own headers a request may carry: X-Ser2net-* ones (3.6.0: who acts on
    this node, X-Ser2net-Acting-User), printable ASCII only; nothing that could stand for
    the request's authentication or framing."""
    return {k: v for k, v in (headers or {}).items()
            if k.lower().startswith("x-ser2net-") and k.isascii() and isinstance(v, str)
            and v.isascii() and v.isprintable() and len(v) <= 600}


def call(url: str, method: str, path: str, *, token: str = "", pin: str = "",
         plain_ok: bool = False, body: Optional[dict] = None, timeout: float = TIMEOUT_S,
         limit: int = REPLY_MAX, deadline: float = DEADLINE_S,
         headers: Optional[dict[str, str]] = None, wait: Optional[float] = None) -> Reply:
    """One request to a node's REST API (path: "/api/v1/..."), as the module docstring
    says, done within `deadline` seconds as a whole. `wait`: how long the node may take for
    its answer once it is connected (`timeout` by default, which stays the limit of the
    connection; the deadline is at least as long). A 401 is NodeError("token-refused");
    any other status is the Reply's (the caller reads its JSON). Raises NodeError."""
    w = where(url)
    if not w.https and not plain_ok:
        raise NodeError("plain-http", "plain HTTP is used only for a node marked as on a "
                        "trusted network")
    if wait is not None:
        deadline = max(deadline, wait)
    end = _Deadline(deadline)
    try:
        return _call(w, method, path, token, pin, body, timeout, limit, end, headers, wait)
    except NodeError:
        if end.fired or end.left() <= 0:   # (or a wait that ended by it: until())
            raise NodeError("unreachable", f"no whole answer within {deadline:g} s") from None
        raise
    finally:
        end.cancel()


def _call(w: Where, method: str, path: str, token: str, pin: str, body: Optional[dict],
          timeout: float, limit: int, end: _Deadline,
          extra: Optional[dict[str, str]] = None, wait: Optional[float] = None) -> Reply:
    if w.https:
        conn, seen, tls = _connect(w, pin, min(timeout, max(0.1, end.left())))
    else:
        conn = http.client.HTTPConnection(w.host, w.port, timeout=timeout)
        seen, tls = "", ""
    end.watch(conn)
    headers = {**_extra(extra), "User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, w.base + path, body=raw, headers=headers)
        end.watch(conn)   # (a plain connection has its socket now)
        end.until(timeout if wait is None else max(timeout, wait))
        resp = conn.getresponse()
        status = resp.status
        if 300 <= status < 400:
            raise NodeError("redirect", f"the node answered with a redirect ({status}) to "
                            f"{(resp.getheader('Location') or '?')[:200]}: enter the address "
                            "it leads to", status=status, fingerprint=seen)
        length = (resp.getheader("Content-Length") or "").strip()
        if length.isdigit() and int(length) > limit:
            raise NodeError("too-large", f"the answer is larger than {limit} bytes",
                            status=status, fingerprint=seen)
        parts: list[bytes] = []
        got = 0
        while True:
            end.until(timeout)
            chunk = resp.read1(min(_CHUNK, limit + 1 - got))   # (what came, at once)
            if not chunk:
                break
            parts.append(chunk)
            got += len(chunk)
            if got > limit:
                raise NodeError("too-large", f"the answer is larger than {limit} bytes",
                                status=status, fingerprint=seen)
            if end.left() <= 0:
                raise NodeError("unreachable", "the answer took too long", status=status,
                                fingerprint=seen)
        if end.fired:   # (its end came from the deadline: the read side shut down)
            raise NodeError("unreachable", "the answer took too long", status=status,
                            fingerprint=seen)
        data = b"".join(parts)
        date = resp.getheader("Date")
        kept = {k.lower(): v for k, v in resp.getheaders()
                if k.lower() in ("content-type", "content-disposition")}
    except NodeError:
        raise
    except (OSError, http.client.HTTPException, UnicodeError) as e:
        raise NodeError("unreachable", _reason(e), fingerprint=seen) from None
    finally:
        conn.close()
    if status == 401:
        raise NodeError("token-refused", "the node refused the token", status=status,
                        fingerprint=seen)
    try:
        parsed = json.loads(data.decode("utf-8")) if data else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        parsed = None
    when = None
    if date:
        try:
            when = email.utils.parsedate_to_datetime(date).timestamp()
        except (TypeError, ValueError, IndexError, OverflowError):
            when = None
    return Reply(status, parsed, when, seen, tls, kept)


STREAM_READ_S = 120.0           # a streamed answer: each read waits this long, at most


class Stream:
    """A node's answer read as it comes (open_stream; 3.6.0: a download of its traffic
    history): `status`, `headers` (lower-case names), `data` (the JSON of an answer other
    than 200, read whole up to REPLY_MAX), read() the body of a 200 a piece at a time
    (blocking; b"" at its end; OSError when it breaks), close()."""

    def __init__(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse,
                 data: Any = None, sock: Any = None) -> None:
        self._conn, self._resp = conn, resp
        # (the socket itself: an answer that closes the connection has taken it from conn)
        self._sock = sock if sock is not None else conn.sock
        self.status = resp.status
        self.headers = {k.lower(): v for k, v in resp.getheaders()}
        self.data = data

    def read(self, size: int = _CHUNK) -> bytes:
        try:
            return self._resp.read1(size)
        except Exception as e:  # (broken off, timed out, closed meanwhile by close())
            raise OSError(_reason(e)) from None

    def wake(self) -> None:
        """Ends a read under way in another thread at once (the connection shut down for
        reading: sockopts.end_reads); close() it after, best on the thread that read."""
        end_reads(self._sock)

    def close(self) -> None:
        """Ends it: woken first (wake), so a read under way in another thread returns at
        once - closing waits for that read."""
        self.wake()
        try:
            self._resp.close()
        finally:
            self._conn.close()


def open_stream(url: str, path: str, *, token: str, pin: str = "", plain_ok: bool = False,
                timeout: float = TIMEOUT_S, read_timeout: float = STREAM_READ_S,
                headers: Optional[dict[str, str]] = None) -> Stream:
    """GET `path` of a node's REST API with its token, as call() does (the certificate
    confirmed, plain HTTP only when trusted, no redirect), but not read whole: a 200's
    body is read as it comes (Stream.read), so a large download passes through without
    being held; any other answer is read (up to REPLY_MAX) as its JSON (Stream.data). A 401
    is NodeError("token-refused"). The caller closes it. Raises NodeError."""
    w = where(url)
    if not w.https and not plain_ok:
        raise NodeError("plain-http", "plain HTTP is used only for a node marked as on a "
                        "trusted network")
    if w.https:
        conn, seen, _tls = _connect(w, pin, timeout)
    else:
        conn, seen = http.client.HTTPConnection(w.host, w.port, timeout=timeout), ""
    headers = {**_extra(headers), "User-Agent": USER_AGENT, "Accept": "*/*",
               "Authorization": f"Bearer {token}"}
    try:
        conn.request("GET", w.base + path, headers=headers)
        sock = conn.sock   # (getresponse() takes it from conn for an answer that closes it)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise NodeError("redirect", f"the node answered with a redirect ({resp.status})",
                            status=resp.status, fingerprint=seen)
        if resp.status == 401:
            raise NodeError("token-refused", "the node refused the token", status=401,
                            fingerprint=seen)
        if sock is not None:   # (the download: longer gaps than a REST answer's)
            sock.settimeout(read_timeout)
        if resp.status == 200:
            return Stream(conn, resp, sock=sock)
        raw = resp.read(REPLY_MAX + 1)
        try:
            data = json.loads(raw.decode("utf-8")) if raw and len(raw) <= REPLY_MAX else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            data = None
        stream = Stream(conn, resp, data, sock=sock)
        stream.close()
        return stream
    except NodeError:
        conn.close()
        raise
    except (OSError, http.client.HTTPException, UnicodeError) as e:
        conn.close()
        raise NodeError("unreachable", _reason(e), fingerprint=seen) from None


def certificate(url: str, timeout: float = TIMEOUT_S) -> tuple[str, bool]:
    """(the SHA-256 of the certificate an https:// node presents now, whether a CA this
    system trusts issued it for the host name) - nothing is sent. Raises NodeError
    ("unreachable")."""
    w = where(url)
    conn = http.client.HTTPSConnection(w.host, w.port, timeout=timeout, context=_no_check())
    try:
        conn.connect()
        seen = _sha256(conn.sock)
    except (OSError, ssl.SSLError) as e:
        raise NodeError("unreachable", _reason(e)) from None
    finally:
        conn.close()
    verified = http.client.HTTPSConnection(w.host, w.port, timeout=timeout, context=_ca_check())
    try:
        verified.connect()
        ca = _sha256(verified.sock) == seen
    except (OSError, ssl.SSLError):
        ca = False
    finally:
        verified.close()
    return seen, ca


def looks_like_health(data: Any) -> bool:
    """Is this GET /api/v1/health's answer of a ser2netweb? ({"status": "ok", "mappings":
    a count}.)"""
    return isinstance(data, dict) and data.get("status") == "ok" and isinstance(
        data.get("mappings"), int) and not isinstance(data.get("mappings"), bool)


# ---------------------------------------------------------------------------- the scan
class ScanRefused(ValueError):
    """A range or ports a scan does not take (the text: English)."""


# IPv6 ranges that stand for IPv4 addresses (IPv4-mapped and -compatible, NAT64, 6to4,
# Teredo): a scan of one would reach IPv4 hosts its own checks never saw - scan those as
# IPv4; and IPv4's "this network", which is no host's
_STANDS_FOR_IPV4 = tuple(ipaddress.ip_network(n) for n in (
    "::ffff:0:0/96", "::/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))
_NO_HOSTS = (ipaddress.ip_network("0.0.0.0/8"),)


def scan_targets(cidr: str, ports: list[int]) -> list[tuple[str, int]]:
    """(address, port) of each probe of a scan of `cidr` on `ports`: at most
    SCAN_ADDRESSES_MAX addresses (a /24 or a smaller IPv4 range, a /120 or a smaller IPv6
    one), not a public range (a scan is for this site's own network: enter a node
    elsewhere by its address) nor an IPv6 link-local one (its addresses need an
    interface), at most SCAN_PORTS_MAX ports. The network's own address
    and its broadcast address are left out of an IPv4 range larger than a /31. Raises
    ScanRefused."""
    try:
        net = ipaddress.ip_network(cidr.strip(), strict=False)
    except ValueError:
        raise ScanRefused(f"{cidr[:60]!r} is not an address range such as 192.168.1.0/24") \
            from None
    if net.num_addresses > SCAN_ADDRESSES_MAX:
        raise ScanRefused(f"{net} has {net.num_addresses} addresses: a scan covers at most "
                          f"{SCAN_ADDRESSES_MAX} (a /24)")
    if net.version == 6 and not net.is_loopback and any(net.overlaps(n) for n in _STANDS_FOR_IPV4):
        raise ScanRefused(f"{net} stands for IPv4 addresses (IPv4-mapped, 6to4, Teredo, "
                          "NAT64): scan the IPv4 range itself")
    if net.version == 6 and net.is_link_local:
        raise ScanRefused(f"{net} is an IPv6 link-local range: its addresses are reached "
                          "through a network interface, which a scan can't name. Scan a "
                          "range of the nodes' other addresses (IPv4, or IPv6 of fd00::/8)")
    if net.is_global or net.is_multicast or net.is_unspecified or net.is_reserved \
            or any(net.overlaps(n) for n in _NO_HOSTS if n.version == net.version):
        raise ScanRefused(f"{net} is not a private, link-local (IPv4) or loopback range: a scan "
                          "covers this site's own network only")
    if not ports or len(ports) > SCAN_PORTS_MAX or any(not 1 <= p <= 65535 for p in ports):
        raise ScanRefused(f"1 to {SCAN_PORTS_MAX} ports of 1..65535")
    hosts = list(net.hosts()) if net.version == 4 and net.prefixlen < 31 else list(net)
    return [(str(a), p) for a in hosts for p in dict.fromkeys(ports)]


async def _exchange(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str,
                    port: int, timeout: float) -> Optional[dict]:
    """GET /api/v1/health on an open connection: its JSON object, or None."""
    hostname = f"[{host}]" if ":" in host else host
    writer.write(f"GET {HEALTH_PATH} HTTP/1.1\r\nHost: {hostname}:{port}\r\nUser-Agent: "
                 f"{USER_AGENT}\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
                 .encode("ascii"))
    await asyncio.wait_for(writer.drain(), timeout)
    raw = b""
    while len(raw) <= PROBE_REPLY_MAX:
        chunk = await asyncio.wait_for(reader.read(PROBE_REPLY_MAX + 1 - len(raw)), timeout)
        if not chunk:
            break
        raw += chunk
    if len(raw) > PROBE_REPLY_MAX:
        return None
    head, _sep, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].split()
    if len(status_line) < 2 or status_line[1] != b"200":
        return None
    if b"transfer-encoding: chunked" in head.lower():
        body = _unchunk(body)
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _unchunk(body: bytes) -> bytes:
    out, rest = b"", body
    while rest:
        size_line, _sep, rest = rest.partition(b"\r\n")
        try:
            size = int(size_line.split(b";")[0], 16)
        except ValueError:
            return b""
        if size == 0:
            break
        out, rest = out + rest[:size], rest[size + 2:]
    return out


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 1.0)
    except (OSError, asyncio.TimeoutError, ssl.SSLError):
        pass


async def probe(host: str, port: int, timeout: float = PROBE_TIMEOUT_S) -> Optional[dict]:
    """Does a ser2netweb answer at host:port? {"address", "port", "scheme", "url",
    "fingerprint" (https), "mappings"}, else None. HTTPS is tried first, then plain HTTP
    (GET /api/v1/health only: no token, no credentials)."""
    for scheme in ("https", "http"):
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(
                host, port, ssl=_no_check() if scheme == "https" else None,
                server_hostname="" if scheme == "https" else None), timeout)
        except ssl.SSLError:
            continue   # (no TLS there: plain HTTP may answer)
        except (ConnectionRefusedError, asyncio.TimeoutError):
            return None   # (nothing listens, or nothing answers in time)
        except OSError:
            if scheme == "https":
                continue   # (closed during the handshake: a plain HTTP server may)
            return None
        try:
            obj = writer.get_extra_info("ssl_object")
            seen = _sha256(obj) if obj is not None else ""
            data = await asyncio.wait_for(_exchange(reader, writer, host, port, timeout),
                                          PROBE_DEADLINE_S)
        except (OSError, asyncio.TimeoutError, ssl.SSLError, ValueError):
            data = None
        finally:
            await _close(writer)
        if data is not None and looks_like_health(data):
            hostname = f"[{host}]" if ":" in host else host
            return {"address": host, "port": port, "scheme": scheme,
                    "url": f"{scheme}://{hostname}:{port}", "fingerprint": seen,
                    "mappings": data["mappings"]}
        if scheme == "https" and seen:
            return None   # (TLS answered: something else, not a ser2netweb)
    return None


async def scan(targets: list[tuple[str, int]], parallel: int = SCAN_PARALLEL,
               timeout: float = PROBE_TIMEOUT_S, progress: Optional[Any] = None) -> list[dict]:
    """probe() every (address, port), at most `parallel` at a time; what answers, in the
    order of `targets`. `progress(done, total)` after each probe."""
    gate = asyncio.Semaphore(max(1, parallel))
    done = 0

    async def one(host: str, port: int) -> Optional[dict]:
        nonlocal done
        async with gate:
            try:
                return await probe(host, port, timeout)
            finally:
                done += 1
                if progress is not None:
                    progress(done, len(targets))

    found = await asyncio.gather(*[one(h, p) for h, p in targets])
    return [f for f in found if f is not None]
