"""The few REST calls of /api/v1/can this package makes (standard library only), and the
server's URLs.

The server URL is what the browser shows for the admin UI, with a path prefix when it sits
behind a reverse proxy: http://lab-pc:8080, https://lab.example.com/ser2netweb."""
from __future__ import annotations

import http.client
import json
import logging
import socket
import ssl
import urllib.parse
from typing import Any, NamedTuple, Optional, Sequence

from .errors import ApiError, AuthError, ConnectError, Forbidden, NotFound, TlsError
from .tls import PinnedHTTPSConnection, TlsOptions

log = logging.getLogger("ser2netweb_can")
API = "/api/v1/can"
_warned_plain: set[str] = set()


class ServerUrl(NamedTuple):
    secure: bool
    host: str
    port: int
    prefix: str   # "" or "/ser2netweb" (no trailing slash)

    @property
    def base(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{'https' if self.secure else 'http'}://{host}:{self.port}{self.prefix}"


def parse_url(url: str) -> ServerUrl:
    """The server's address from its URL (http, https, ws or wss); ValueError otherwise."""
    if not url:
        raise ValueError("no server URL: give --url, set SER2NETWEB_URL or write it into "
                         "the config file")
    parts = urllib.parse.urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https", "ws", "wss") or not parts.hostname:
        raise ValueError(f"{url!r} is not a server URL: write it with http:// or https://, "
                         "as the browser shows it (for example https://lab-pc:8080)")
    secure = scheme in ("https", "wss")
    try:
        port = parts.port or (443 if secure else 80)
    except ValueError:
        raise ValueError(f"{url!r}: the port is not a number from 1 to 65535") from None
    prefix = parts.path.rstrip("/")
    for tail in ("/api/v1/can", "/api/v1"):   # a URL copied from the API is fine too
        if prefix.endswith(tail):
            prefix = prefix[:-len(tail)]
            break
    return ServerUrl(secure, parts.hostname, port, prefix)


def bus_path(bus_id: str, *rest: str) -> str:
    return "/".join([f"{API}/buses/{urllib.parse.quote(bus_id, safe='')}", *rest])


def stream_url(url: str, bus_id: str) -> str:
    u = parse_url(url)
    host = f"[{u.host}]" if ":" in u.host else u.host
    return f"{'wss' if u.secure else 'ws'}://{host}:{u.port}{u.prefix}{bus_path(bus_id, 'stream')}"


def warn_plain(u: ServerUrl, token: Optional[str]) -> None:
    """Once per host: a token sent without TLS to another computer can be read on the way."""
    if token and not u.secure and u.host not in ("127.0.0.1", "::1", "localhost") \
            and u.host not in _warned_plain:
        _warned_plain.add(u.host)
        log.warning("the token is sent to %s without TLS (http://): use https:// when the "
                    "network is not trusted", u.host)


def check_token(token: Optional[str]) -> None:
    """ValueError for a token no HTTP header can carry. (http.client's own error quotes the
    header, and with it the token.)"""
    if token and any(ord(c) < 0x20 or ord(c) == 0x7F or ord(c) > 0xFF for c in token):
        raise ValueError("the API token has a line end or another character a token does not "
                         "have: copy it again")


class RestClient:
    """Blocking REST calls with the bearer token; errors become ApiError subclasses."""

    def __init__(self, url: str, token: Optional[str] = None, tls: Optional[TlsOptions] = None,
                 timeout: float = 10.0, user_agent: str = "ser2netweb-can") -> None:
        self.url = parse_url(url)
        check_token(token)
        self.token = token or None
        self.tls = tls or TlsOptions()
        self.timeout = timeout
        self.user_agent = user_agent

    # ------------------------------------------------------------------ generic
    def request(self, method: str, path: str, body: Any = None,
                query: Optional[dict[str, str]] = None) -> Any:
        u = self.url
        warn_plain(u, self.token)
        target = u.prefix + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        headers = {"Accept": "application/json", "User-Agent": self.user_agent}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn: http.client.HTTPConnection
        if u.secure:
            conn = PinnedHTTPSConnection(u.host, u.port, pin=self.tls.pin(),
                                         context=self.tls.context(), timeout=self.timeout)
        else:
            conn = http.client.HTTPConnection(u.host, u.port, timeout=self.timeout)
        try:
            conn.request(method, target, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except TlsError:
            raise
        except ssl.SSLCertVerificationError as e:
            raise TlsError(f"{u.host}: the server's certificate was not accepted "
                           f"({e.verify_message or e}); give the CA file (--ca-file) or the "
                           "certificate's fingerprint (--fingerprint)") from None
        except (OSError, http.client.HTTPException) as e:
            if isinstance(e, socket.timeout):
                raise ConnectError(f"{u.base}: no answer within {self.timeout:g} s") from None
            raise ConnectError(f"{u.base}: {e}") from None
        finally:
            conn.close()
        data: Any = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                data = None
        if 200 <= status < 300:
            return data
        raise api_error(status, data, raw)

    def get(self, path: str, query: Optional[dict[str, str]] = None) -> Any:
        return self.request("GET", path, query=query)

    # ------------------------------------------------------------------ CAN
    def buses(self) -> list[dict[str, Any]]:
        """Every bus: its settings and its status (bus_status() reads the latter)."""
        data = self.get(API + "/buses")
        if isinstance(data, dict):
            data = data.get("buses", data.get("items", []))
        return [b for b in data or [] if isinstance(b, dict)]

    def bus(self, bus: str) -> dict[str, Any]:
        """The bus of this id or name: an id first, then the name as written, then the name
        ignoring case. One GET /buses: asking for a name as an id would cost a 404 in the
        server's log for every command."""
        all_buses = self.buses()
        hits = [b for b in all_buses if str(b.get("id", "")) == bus]
        if len(hits) == 1:
            return hits[0]
        for same in (lambda n: n == bus, lambda n: n.casefold() == bus.casefold()):
            hits = [b for b in all_buses if same(str(b.get("name", "")))]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise NotFound(404, "not_found", f"more than one CAN bus is called {bus!r}: "
                               "use its id (ser2netweb-can buses lists them)")
        names = ", ".join(str(b.get("name") or b.get("id")) for b in all_buses) or "none"
        raise NotFound(404, "not_found", f"no CAN bus {bus!r} on {self.url.base} "
                       f"(there are: {names})")

    def status(self, bus_id: str) -> dict[str, Any]:
        data = self.get(bus_path(bus_id, "status"))
        return data if isinstance(data, dict) else {}

    def put_settings(self, bus_id: str, settings: dict[str, Any]) -> Any:
        return self.request("PUT", bus_path(bus_id, "settings"), settings)

    def lock(self, bus_id: str, minutes: float, note: str = "",
             kinds: Sequence[str] = ("tx", "config")) -> Any:
        return self.request("POST", bus_path(bus_id, "lock"),
                            {"kinds": list(kinds), "minutes": minutes, "note": note})

    def unlock(self, bus_id: str, kinds: Optional[Sequence[str]] = None) -> Any:
        return self.request("DELETE", bus_path(bus_id, "lock"),
                            query={"kinds": ",".join(kinds)} if kinds else None)


def bus_status(bus: dict[str, Any]) -> dict[str, Any]:
    """The status part of an entry of GET /buses (or the entry itself, when the server
    merges both)."""
    for key in ("status", "snapshot"):
        if isinstance(bus.get(key), dict):
            return bus[key]
    return bus


def api_error(status: int, data: Any, raw: bytes = b"") -> ApiError:
    code, detail = "", ""
    if isinstance(data, dict):
        code = str(data.get("error") or "")
        detail = str(data.get("detail") or data.get("message") or "")
    elif raw:
        detail = raw[:200].decode("utf-8", "replace").strip()
    cls = {401: AuthError, 403: Forbidden, 404: NotFound}.get(status, ApiError)
    if status == 401 and not detail:
        detail = "the server wants a valid API token (--token, SER2NETWEB_TOKEN)"
    return cls(status, code, detail)
