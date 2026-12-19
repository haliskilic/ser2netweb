"""What the CAN end-to-end tests (test_can_api, test_can_ws) share: a server with simulated
CAN buses, accounts of each role, REST API tokens of each kind, and a JSON client.

The simulated bus (ser2netweb/can/sim.py) lives inside the server's process, so a test
can't put a SimNode of its own on it. Instead two configured buses share one simulated
bus (the same adapter.channel): "lab" and "peer" both take part (they acknowledge each
other's frames), so what one sends the other receives, as two adapters on one cable.
"quiet" listens only on the same bus; "off" is switched off. The bus runs at 125 kbit/s:
a frame takes about a millisecond, and the tests wait generously."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from tests._server import Browser, ui_cookie

from ser2netweb.web.auth import hash_password, hash_token

PW = "can-e2e-pass-1"
LAB, PEER, QUIET, OFF = "lab000000001", "peer00000001", "quiet0000001", "off000000001"
CHANNEL = "s2n-e2e"
BITRATE = 125000
# REST API tokens: admin-issued (named) ones, and personal ones (Settings -> Access tokens)
VIEW_T, OP_T, ADMIN_T = "s2n_can-e2e-viewer", "s2n_can-e2e-operator", "s2n_can-e2e-admin"
EXPIRED_T = "s2n_can-e2e-expired"
P_OP = "s2n_can-e2e-personal-op"        # account "op" (operator), token role admin
P_VIEW = "s2n_can-e2e-personal-view"    # account "view" (viewer), token role operator
P_GONE = "s2n_can-e2e-personal-gone"    # account "dora", deleted by the test


_PW_HASH: list[str] = []


def users() -> list[dict]:
    if not _PW_HASH:   # (made once: a hash takes a while by design)
        _PW_HASH.append(hash_password(PW))
    return [{"username": u, "password_hash": _PW_HASH[0], "role": r, "pwd_version": 1}
            for u, r in (("admin", "admin"), ("op", "operator"), ("op2", "operator"),
                         ("view", "viewer"), ("dora", "operator"))]


def token(tid: str, name: str, raw: str, role: str, expires: float = 0.0, **extra) -> dict:
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": expires, **extra}


def bus(bid: str, name: str, *, listen_only: bool = False, tx: bool = True,
        enabled: bool = True, channel: str = CHANNEL, **tx_extra) -> dict:
    return {"id": bid, "name": name, "enabled": enabled,
            "adapter": {"backend": "sim", "channel": channel},
            "bus": {"bitrate": BITRATE, "listen_only": listen_only, "restart_ms": 100},
            "tx": {"enabled": tx, "max_age_ms": 5000, **tx_extra}}


def config(**extra) -> dict:
    return {
        "users": users(),
        "api_tokens": [token("00000000000000a1", "monitor", VIEW_T, "viewer"),
                       token("00000000000000a2", "robot", OP_T, "operator"),
                       token("00000000000000a3", "root", ADMIN_T, "admin"),
                       token("00000000000000a4", "old", EXPIRED_T, "operator",
                             expires=time.time() - 60)],
        "personal_tokens": [
            token("00000000000000b1", "laptop", P_OP, "admin", user="op", source="local"),
            token("00000000000000b2", "script", P_VIEW, "operator", user="view",
                  source="local"),
            token("00000000000000b3", "ci", P_GONE, "operator", user="dora", source="local")],
        "can_buses": [bus(LAB, "lab", operators_may_configure=True),
                      bus(PEER, "peer", allow_ids="100-1FF, 7DF, 18DA0000x-18DAFFFFx"),
                      bus(QUIET, "quiet", listen_only=True, tx=False),
                      bus(OFF, "off", enabled=False, channel="s2n-e2e-off")],
        **extra,
    }


class Api:
    """JSON calls: with a REST token (/api/v1/can), or a browser's session (/api/can, the
    CSRF header for a change)."""

    def __init__(self, base: str, token: str | None = None, browser: Browser | None = None):
        self.base, self.token, self.browser = base, token, browser
        self.prefix = "/api/can" if browser is not None else "/api/v1/can"

    def call(self, method: str, path: str, body=None, raw: bytes | None = None,
             csrf: bool = True, headers: dict | None = None):
        """(status, the answer as JSON, or text when it is none)."""
        h = dict(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode()
                                            if body is not None else None)
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        url = self.base + (path if path.startswith("/api") else self.prefix + path)
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        if self.browser is not None:
            if csrf and method not in ("GET", "HEAD"):
                h["X-CSRF-Token"] = self.browser.csrf()
                req = urllib.request.Request(url, data=data, headers=h, method=method)
            st, _h, body_bytes = self.browser._open(req)
        else:
            try:
                r = urllib.request.urlopen(req, timeout=30)
                st, body_bytes = r.status, r.read()
            except urllib.error.HTTPError as e:
                st, body_bytes = e.code, e.read()
        text = body_bytes.decode("utf-8", "replace")
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text

    def get(self, path: str, **kw):
        return self.call("GET", path, **kw)

    def post(self, path: str, body=None, **kw):
        return self.call("POST", path, body if body is not None else {}, **kw)

    def put(self, path: str, body=None, **kw):
        return self.call("PUT", path, body if body is not None else {}, **kw)

    def patch(self, path: str, body=None, **kw):
        return self.call("PATCH", path, body if body is not None else {}, **kw)

    def delete(self, path: str, **kw):
        return self.call("DELETE", path, **kw)


def signed_in(base: str, username: str) -> Browser:
    b = Browser(base)
    b.login(username, PW)
    return b


def session_cookie(b: Browser, port) -> str:
    """The Cookie header of a browser's session (for a WebSocket)."""
    c = b.cookie("ser2net_session")
    return f"{ui_cookie('ser2net_session', port)}={c.value}"


def until(predicate, timeout: float = 15.0, what: str = "") -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what or predicate}")


def running(api: Api, bid: str, timeout: float = 20.0) -> dict:
    """Wait until the bus runs (its adapter open); its status."""
    out: dict = {}

    def check() -> bool:
        st, snap = api.get(f"/buses/{bid}/status")
        out.update(snap if st == 200 and isinstance(snap, dict) else {})
        return st == 200 and snap.get("state") == "running"

    until(check, timeout, f"bus {bid} running")
    return out


def quote(text: str) -> str:
    return urllib.parse.quote(text, safe="")
