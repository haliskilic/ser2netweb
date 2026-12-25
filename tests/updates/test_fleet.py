"""The Fleet updates page (3.5.0: ser2netweb/updates/fleet.py, fleetnet.py,
web/routes/fleet.py): remote nodes added by their address and a token, their TLS
certificate pinned, the actions on several nodes at once, the rollout with remote nodes,
the subnet scan.

  * config.json's fleet section: written only when it has nodes, loaded back as it was; a
    node that can't be used left out with a note, a fingerprint that is none dropped (to be
    confirmed again), a switch that is no boolean read as the safe value; a backup restore
    keeps the nodes and their tokens unless its accounts and credentials are restored;
  * the requests (fleetnet): the certificate confirmed is taken (the token sent), another
    one refused before anything is sent (tls-changed / tls-unconfirmed, with its
    fingerprint) unless a CA this system trusts issued it for the name; plain HTTP only
    with the trust tick (nothing sent otherwise); no redirect followed (the address it
    names gets nothing); an answer too large refused;
  * the scan: what answers GET /api/v1/health as ser2netweb on a small range of loopback
    addresses (HTTPS and HTTP, another server not), a /23, a public range and too many
    ports refused, at most SCAN_PARALLEL at a time;
  * three real nodes in this process (uvicorn on 127.0.0.1; a self-signed certificate on
    two): the manager adds a node by REST (its certificate first: 409 with the
    fingerprint, a wrong one, a wrong token, then 201 with a token the node made by the
    enrolment), one over HTTP only with the tick and monitor only; GET /fleet/nodes has
    no token in it; Check now and Install reach the node that may (the stand-in installer
    gets the release), the monitor-only node is skipped; a new certificate on a node:
    tls-changed, nothing sent, confirmed by REST, reachable again; a rollout over two
    remote nodes stops when the first fails (the other "not asked"); the page, its table,
    the add dialog's two steps, the scan form; the audit lines (fleet_node_add,
    fleet_check, fleet_install, fleet_node_certificate, update_rollout_*), and the target's
    own (api_token_enroll, update_check by the token);
  * the fleet view's note when the versions differ only because of the update rings.

Run: python3 tests/updates/test_fleet.py (it binds addresses of 127.0.0.0/8 other than 127.0.0.1:
run it in a network namespace, as the full suite)
"""
import asyncio
import contextlib
import http.server
import json
import os
import secrets
import shutil
import ssl
import tempfile
import threading
import time
import types

import uvicorn
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import _close_loggers
from tests._fake_github import FakeGitHub
from tests._pki import TestCA
from tests._server import Browser, free_port

from ser2netweb import __version__, layout
from ser2netweb.config import AppConfig, ConfigStore, FleetSettings, ScopedToken
from ser2netweb.state import LOG_STDOUT_ENV, AppState
from ser2netweb.updates import fleetnet, howto, install
from ser2netweb.updates.fleet import Fleet, FleetRefused
from ser2netweb.updates.fleetnet import NodeError
from ser2netweb.updates.version import parse as parse_v
from ser2netweb.web import auth
from ser2netweb.web.routes import cluster as cluster_routes
from ser2netweb.web.server import build_app, make_templates

os.environ.setdefault(LOG_STDOUT_ENV, "off")
V = parse_v(__version__)
PATCH = f"{V.major}.{V.minor}.{V.patch + 1}"
PW = "fleet-test-pass-1"
TOKEN = "s2n_the_managers_admin_token"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_install_kind = howto.install_kind
howto.install_kind = lambda kind=None, root="/": (
    layout.PIP if kind is None else _install_kind(kind, root))


class Fake(install.Installer):
    """An installer that restarts ser2netweb and notes what it is asked."""

    def __init__(self):
        super().__init__(kind=install.WINDOWS_SERVICE, restarts=True)
        self.calls: list = []

    def available(self):
        return True, ""

    def begin(self, data_dir, request):
        self.calls.append(request)


@contextlib.contextmanager
def installer(fake):
    kept = install.installer_for
    install.installer_for = lambda state, **kw: fake
    try:
        yield fake
    finally:
        install.installer_for = kept


def node_dict(**kw):
    d = {"id": "0123456789abcdef", "name": "line-7", "url": "https://10.1.2.3:8443",
         "token": "s2n_a_token", "tls_sha256": "ab" * 32, "plain_http_trusted": False,
         "may_install": True}
    d.update(kw)
    return d


# ---------------------------------------------------------------------------- config
def test_config():
    cfg = AppConfig.from_dict({"fleet": {"nodes": [node_dict()]}})
    assert cfg.load_notes == [], cfg.load_notes
    saved = json.loads(json.dumps(cfg.to_dict()))
    assert saved["fleet"] == {"nodes": [node_dict()]}, saved["fleet"]
    assert AppConfig.from_dict(saved).to_dict() == cfg.to_dict()
    cfg.validate()
    assert "fleet" not in AppConfig.from_dict({"fleet": {"nodes": []}}).to_dict()
    odd = FleetSettings.from_dict({"nodes": [
        node_dict(url="ftp://x"), node_dict(id="nothex", url="HTTPS://Node.Example:9443/x/",
                                            tls_sha256="AB:" * 31 + "AB"),
        node_dict(id="0123456789abcdef", url="https://b:1", token="has space"),
        node_dict(id="0123456789abcdee", url="https://c:1", tls_sha256="nope",
                  plain_http_trusted="yes", may_install="no"),
        "nonsense"]}, said := [])
    assert [(n.url, n.tls_sha256) for n in odd.nodes] == [
        ("https://node.example:9443/x", "ab" * 32), ("https://c:1", "")], odd.nodes
    assert odd.nodes[0].id != "nothex" and len(odd.nodes[0].id) == 16
    assert odd.nodes[1].plain_http_trusted is False and odd.nodes[1].may_install is False
    assert sum("left out" in s for s in said) == 3 and any(
        "to be confirmed again" in s for s in said) and sum(
        "is not true or false" in s for s in said) == 2, said
    odd.validate()
    print("config.json: the fleet section written only with nodes, loaded back as it was; "
          "a node that can't be used left out with a note; a fingerprint that is none "
          "dropped; a switch that is no boolean read as the safe value  OK")


def test_restore_keeps_nodes():
    from tests._asgi import App, cookies
    csrf = "fleet-restore-csrf"
    base = {"users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                       "role": "admin", "pwd_version": 1}],
            "fleet": {"nodes": [node_dict()]}}
    with App(base) as a:
        st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                     "_csrf": csrf},
                          headers={"Cookie": f"ser2net_csrf={csrf}"})
        cookie = f"ser2net_csrf={csrf}; ser2net_session={cookies(h)['ser2net_session'][0]}"
        a.loop.run_until_complete(a.state.write_config())      # a backup with node A
        name = a.state.store.backup_names()[0] if a.state.store.backup_names() else None
        async def other():
            async with a.state.edit_config():
                a.state.config.fleet.nodes[0].token = "s2n_a_newer_token"
        a.loop.run_until_complete(other())
        names = a.state.store.backup_names()
        name = next(n for n in names if "s2n_a_token" in a.state.store.read_backup(n))
        st, _h, _b = a.call("POST", "/settings/backups/restore",
                            fields={"_csrf": csrf, "name": name}, headers={"Cookie": cookie})
        assert st in (200, 303), st
        assert a.state.config.fleet.nodes[0].token == "s2n_a_newer_token"
        st, _h, _b = a.call("POST", "/settings/backups/restore",
                            fields={"_csrf": csrf, "name": name, "accounts": "1"},
                            headers={"Cookie": cookie})
        assert a.state.config.fleet.nodes[0].token == "s2n_a_token"
    print("a backup restore keeps the remote nodes and their tokens, unless its accounts and "
          "credentials are restored too  OK")


# ---------------------------------------------------------------------------- requests
class Recorder(http.server.BaseHTTPRequestHandler):
    """A stand-in node: /api/v1/health and /api/v1/info; /redirect answers 302 to
    `server.redirect_to`; /big answers 2 MiB. Notes each request (path, Authorization)."""

    def log_message(self, *args):
        pass

    def _send(self, status, body, ctype="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        if self.path == "/api/v1/health":
            return self._send(200, json.dumps(self.server.health).encode())
        if self.path == "/api/v1/info":
            return self._send(200, json.dumps({"version": "3.5.0", "api": "1.9.0",
                                               "features": ["fleet"]}).encode())
        if self.path == "/redirect":
            return self._send(302, b"", extra={"Location": self.server.redirect_to})
        if self.path == "/big":
            return self._send(200, b"x" * (2 * 1024 * 1024 + 10))
        if self.path == "/big-no-length":   # (HTTP/1.0: the body ends when it closes)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            for _i in range(40):
                self.wfile.write(b"x" * 65536)
            return None
        if self.path == "/drip":   # a byte at a time, each well within the read timeout
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            for _i in range(1000):
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.2)
            return None
        return self._send(404, b"{}")


class _Quiet(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass   # (a client that closed after looking at the certificate)


class Stand:
    """Recorder on `host`, port 0; TLS with (cert, key) when given."""

    def __init__(self, host="127.0.0.1", tls=None, health=None):
        self.httpd = _Quiet((host, 0), Recorder)
        self.httpd.seen = []
        self.httpd.health = health if health is not None else {"status": "ok", "mappings": 3}
        self.httpd.redirect_to = ""
        self.scheme = "http"
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(*tls)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
            self.scheme = "https"
        self.host, self.port = host, self.httpd.server_address[1]
        self.url = f"{self.scheme}://{host}:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def seen(self):
        return self.httpd.seen

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def sha256_of(cert_path):
    import hashlib
    with open(cert_path, encoding="ascii") as fh:
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read())).hexdigest()


def test_requests():
    tmp = tempfile.mkdtemp(prefix="s2n-fleetnet-")
    ca = TestCA(tmp)
    self_cert = ca.issue(tmp, "self", ["127.0.0.1"], self_signed=True)
    ca_cert = ca.issue(tmp, "ca", ["127.0.0.1"])
    other = ca.issue(tmp, "other", ["127.0.0.1"], self_signed=True)
    stands = []
    try:
        s = Stand(tls=self_cert)
        stands.append(s)
        pin = sha256_of(self_cert[0])
        r = fleetnet.call(s.url, "GET", "/api/v1/info", token="s2n_secret", pin=pin)
        assert r.status == 200 and r.tls == "pinned" and r.fingerprint == pin, r
        assert s.seen[-1] == ("/api/v1/info", "Bearer s2n_secret"), s.seen
        assert r.date is not None and abs(r.date - time.time()) < 5, r.date
        n = len(s.seen)
        for bad_pin, code in ((sha256_of(other[0]), "tls-changed"), ("", "tls-unconfirmed")):
            try:
                fleetnet.call(s.url, "GET", "/api/v1/info", token="s2n_secret", pin=bad_pin)
            except NodeError as e:
                assert e.code == code and e.fingerprint == pin, (e.code, e.fingerprint)
            else:
                raise AssertionError("another certificate was taken")
        assert len(s.seen) == n, "a request went to a node whose certificate is not the one"
        assert fleetnet.certificate(s.url) == (pin, False)
        # (what Settings -> Admin TLS shows of a node's own certificate, to compare)
        from ser2netweb.web import certinfo
        info = certinfo.read(self_cert[0])
        assert info.sha256 == pin and info.fingerprint() == ":".join(
            pin.upper()[i:i + 2] for i in range(0, 64, 2)), info
        # a certificate a trusted CA issued for the name: taken by name, also unpinned
        c = Stand(tls=ca_cert)
        stands.append(c)
        kept = os.environ.get("SSL_CERT_FILE")
        os.environ["SSL_CERT_FILE"] = ca.path
        try:
            r = fleetnet.call(c.url, "GET", "/api/v1/info", token="t", pin="ab" * 32)
            assert r.status == 200 and r.tls == "ca" and r.fingerprint == sha256_of(
                ca_cert[0]), r
            assert fleetnet.certificate(c.url) == (sha256_of(ca_cert[0]), True)
        finally:
            if kept is None:
                os.environ.pop("SSL_CERT_FILE", None)
            else:
                os.environ["SSL_CERT_FILE"] = kept
        try:
            fleetnet.call(c.url, "GET", "/api/v1/info", token="t", pin="ab" * 32)
            raise AssertionError("an untrusted CA's certificate was taken")
        except NodeError as e:
            assert e.code == "tls-changed", e.code
        # plain HTTP: only with the tick; nothing is sent without it
        h = Stand()
        stands.append(h)
        try:
            fleetnet.call(h.url, "GET", "/api/v1/info", token="s2n_secret")
            raise AssertionError("plain HTTP without the tick")
        except NodeError as e:
            assert e.code == "plain-http", e.code
        assert h.seen == [], h.seen
        r = fleetnet.call(h.url, "GET", "/api/v1/info", token="s2n_secret", plain_ok=True)
        assert r.status == 200 and r.tls == "" and h.seen == [("/api/v1/info",
                                                               "Bearer s2n_secret")], h.seen
        # no redirect followed: the address it names gets nothing
        target = Stand()
        stands.append(target)
        h.httpd.redirect_to = target.url + "/api/v1/info"
        try:
            fleetnet.call(h.url, "GET", "/redirect", token="s2n_secret", plain_ok=True)
            raise AssertionError("a redirect was followed")
        except NodeError as e:
            assert e.code == "redirect" and e.status == 302, (e.code, e.status)
        assert target.seen == [], target.seen
        try:
            fleetnet.call(h.url, "GET", "/big", plain_ok=True)
            raise AssertionError("2 MiB read")
        except NodeError as e:
            assert e.code == "too-large", e.code
        try:   # (no Content-Length: the read itself stops at the limit)
            fleetnet.call(h.url, "GET", "/big-no-length", plain_ok=True)
            raise AssertionError("2.5 MiB without a length read")
        except NodeError as e:
            assert e.code == "too-large", e.code
        # a node that answers a byte at a time: ended by the call's deadline
        began = time.monotonic()
        try:
            fleetnet.call(h.url, "GET", "/drip", plain_ok=True, timeout=1.0, deadline=1.5)
            raise AssertionError("a dripping answer was waited for")
        except NodeError as e:
            assert e.code == "unreachable" and "within 1.5 s" in str(e), (e.code, str(e))
        assert time.monotonic() - began < 4, time.monotonic() - began
        # over TLS too (the read side shut down: the read sees a clean end), and the thread
        # it ran on makes its next call as before
        from concurrent.futures import ThreadPoolExecutor
        one = ThreadPoolExecutor(1)
        try:
            for _ in range(2):
                try:
                    one.submit(fleetnet.call, s.url, "GET", "/drip", pin=pin, timeout=1.0,
                               deadline=1.5).result(10)
                    raise AssertionError("a dripping answer was waited for (TLS)")
                except NodeError as e:
                    assert e.code == "unreachable" and "within 1.5 s" in str(e), \
                        (e.code, str(e))
                r = one.submit(fleetnet.call, s.url, "GET", "/api/v1/info", token="t",
                               pin=pin).result(10)
                assert r.status == 200, r
        finally:
            one.shutdown()
        # a user name and password never over plain HTTP (nothing is sent)
        n = len(h.seen)
        try:
            asyncio.run(Fleet(types.SimpleNamespace()).enroll(
                url=h.url, tls_sha256="", plain_http_trusted=True, user="admin",
                password="pw", totp="", scope="fleet-update", label="x"))
            raise AssertionError("credentials over plain HTTP")
        except FleetRefused as e:
            assert e.code == "https-only", e.code
        assert len(h.seen) == n
        # nothing listens
        try:
            fleetnet.call(f"https://127.0.0.1:{free_port()}", "GET", "/api/v1/info", pin=pin,
                          timeout=2)
            raise AssertionError("nothing listens there")
        except NodeError as e:
            assert e.code == "unreachable", e.code
    finally:
        for st in stands:
            st.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("requests: the certificate confirmed is taken; another one refused before anything "
          "is sent (tls-changed / tls-unconfirmed, with its fingerprint) unless a trusted CA "
          "issued it for the name; plain HTTP only with the tick; no redirect followed; an "
          "answer too large refused; nothing listening: unreachable  OK")


# ---------------------------------------------------------------------------- the scan
def test_scan():
    tmp = tempfile.mkdtemp(prefix="s2n-fleetscan-")
    ca = TestCA(tmp)
    cert = ca.issue(tmp, "scan", ["127.0.0.3"], self_signed=True)
    stands = []
    try:
        plain = Stand("127.0.0.2")
        tls = Stand("127.0.0.3", tls=cert)
        other = Stand("127.0.0.4", health={"status": "ok"})     # (not a ser2netweb answer)
        stands += [plain, tls, other]
        ports = sorted({plain.port, tls.port, other.port})
        targets = fleetnet.scan_targets("127.0.0.0/29", ports)
        assert len(targets) == 6 * len(ports), targets   # (.1 to .6: hosts of a /29)
        found = asyncio.run(fleetnet.scan(targets, timeout=1.0))
        got = sorted((f["address"], f["port"], f["scheme"], f["mappings"]) for f in found)
        assert got == [("127.0.0.2", plain.port, "http", 3),
                       ("127.0.0.3", tls.port, "https", 3)], got
        assert next(f for f in found if f["scheme"] == "https")["fingerprint"] == \
            sha256_of(cert[0])
        assert all(p == "/api/v1/health" for p, _a in plain.seen + tls.seen + other.seen)
        assert all(a is None for _p, a in plain.seen + tls.seen + other.seen)
        for cidr, ports_, why in (("10.0.0.0/23", [80], "at most 256"),
                                  ("8.8.8.0/24", [80], "not a private"),
                                  ("10.0.0.0/24", [1, 2, 3, 4, 5], "1 to 4 ports"),
                                  ("10.0.0.0/24", [70000], "1 to 4 ports"),
                                  ("nonsense", [80], "not an address range"),
                                  # (IPv6 that stands for IPv4: mapped, 6to4, Teredo, NAT64)
                                  ("::ffff:8.8.8.0/120", [80], "stands for IPv4"),
                                  ("::ffff:192.168.1.0/120", [80], "stands for IPv4"),
                                  ("2002:808:800::/120", [80], "stands for IPv4"),
                                  ("2001::/120", [80], "stands for IPv4"),
                                  ("64:ff9b::808:800/120", [80], "stands for IPv4"),
                                  # (its addresses need an interface, which a scan has not)
                                  ("fe80::/120", [80], "IPv6 link-local"),
                                  ("0.0.0.0/24", [80], "not a private")):
            try:
                fleetnet.scan_targets(cidr, ports_)
                raise AssertionError(f"{cidr} {ports_} scanned")
            except fleetnet.ScanRefused as e:
                assert why in str(e), (cidr, str(e))
        assert len(fleetnet.scan_targets("fd00::/120", [8080])) == 256
        assert len(fleetnet.scan_targets("169.254.7.0/24", [8080])) == 254
        # at most SCAN_PARALLEL connections at a time
        live = peak = 0

        async def counted(host, port, timeout):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1
        kept = fleetnet.probe
        fleetnet.probe = counted
        try:
            asyncio.run(fleetnet.scan(fleetnet.scan_targets("10.9.0.0/24", [1, 2]), parallel=8))
        finally:
            fleetnet.probe = kept
        assert peak == 8, peak
    finally:
        for st in stands:
            st.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("the scan: HTTPS and HTTP ser2netweb nodes of a small loopback range found (with "
          "the certificate's fingerprint), another server not; only GET /api/v1/health, no "
          "token; a /23, a public range, too many ports refused; at most SCAN_PARALLEL at "
          "a time  OK")


# ---------------------------------------------------------------------------- nodes
class Node:
    """A ser2netweb in this process: its web UI on 127.0.0.1 (uvicorn, an event loop of its
    own in a thread), with TLS when given a certificate."""

    def __init__(self, instance_id, name, port, *, tls=None, updates=None, more=None):
        self.port, self.tls = port, tls
        self.tmp = tempfile.mkdtemp(prefix="s2n-fleet-")
        cfg = {"instance_id": instance_id, "secret_key": secrets.token_hex(16),
               "admin_ui": {"bind_ip": "127.0.0.1", "port": port, "node_name": name},
               "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                          "role": "admin", "pwd_version": 1}],
               "api_token_hash": auth.hash_token(TOKEN), "api_token_role": "admin",
               "updates": updates or {"mode": "notify", "sources": [{"kind": "github"}]},
               **(more or {})}
        self.state = AppState(ConfigStore(os.path.join(self.tmp, "config.json")),
                              AppConfig.from_dict(cfg))
        self.updates = self.state.updates
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.serve(tls)

    def serve(self, tls):
        self.tls = tls
        extra = {"ssl_certfile": tls[0], "ssl_keyfile": tls[1]} if tls else {}
        self.server = uvicorn.Server(uvicorn.Config(
            build_app(self.state), host="127.0.0.1", port=self.port, lifespan="off",
            log_config=None, log_level="warning", access_log=False, **extra))
        self.serving = asyncio.run_coroutine_threadsafe(self.server.serve(), self.loop)
        end = time.monotonic() + 15
        while not self.server.started:
            assert time.monotonic() < end and not self.serving.done(), "the node did not start"
            time.sleep(0.05)

    def unserve(self):
        self.server.should_exit = True
        with contextlib.suppress(Exception):
            self.serving.result(15)

    @property
    def url(self):
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}"

    def run(self, coro, timeout=60.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self):
        with contextlib.suppress(Exception):
            self.run(self.state.fleet.stop_task())
            self.run(self.state.rollout.stop_task())
            self.run(self.updates.stop())
        self.unserve()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.tmp, ignore_errors=True)


def rest(node, method, path, body=None, token=TOKEN):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(
        f"{node.url}/api/v1{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # (the test's own nodes)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        r = urllib.request.urlopen(req, timeout=60, context=ctx)
    except urllib.error.HTTPError as e:
        r = e
    text = r.read().decode()
    try:
        return r.status, json.loads(text), text
    except ValueError:
        return r.status, text, text


def wait_action(node, timeout=60):
    node.run(node.state.fleet.wait(), timeout)
    return node.state.fleet.status()


def by_name(status):
    return {n["name"]: (n["state"], n["detail"]) for n in status["nodes"]}


def test_nodes():
    tmp = tempfile.mkdtemp(prefix="s2n-fleet-pki-")
    ca = TestCA(tmp)
    b_cert = ca.issue(tmp, "b", ["127.0.0.1"], self_signed=True)
    b_cert2 = ca.issue(tmp, "b2", ["127.0.0.1"], self_signed=True)
    d_cert = ca.issue(tmp, "d", ["127.0.0.1"], self_signed=True)
    nodes = []
    with FakeGitHub() as gh, installer(Fake()) as fake:
        gh.publish(PATCH)
        try:
            a = Node("f1ee7a0000000001", "manager", free_port())
            b = Node("f1ee7b0000000002", "line-b", free_port(), tls=b_cert)
            c = Node("f1ee7c0000000003", "line-c", free_port())
            d = Node("f1ee7d0000000004", "line-d", free_port(), tls=d_cert)
            nodes += [a, b, c, d]
            for n in (b, c, d):
                n.updates.api = n.updates.site = gh.url
            fp_b = sha256_of(b_cert[0])
            # ---- adding B: its certificate first, then a token
            st, doc, _t = rest(a, "POST", "/fleet/nodes", {"url": b.url, "token": "s2n_x"})
            assert st == 409 and doc["error"] == "tls_unconfirmed" and \
                doc["tls_sha256"] == fp_b, (st, doc)
            st, doc, _t = rest(a, "POST", "/fleet/nodes", {"url": b.url, "token": "s2n_x",
                                                           "tls_sha256": "ab" * 32})
            assert st == 409 and doc["error"] == "tls_mismatch", (st, doc)
            st, doc, _t = rest(a, "POST", "/fleet/nodes", {"url": b.url, "token": "s2n_x",
                                                           "tls_sha256": fp_b})
            assert st == 409 and doc["error"] == "token_refused", (st, doc)
            # the token made by B for A's page (the enrolment), with B's admin password
            token_b = a.run(a.state.fleet.enroll(
                url=b.url, tls_sha256=fp_b, plain_http_trusted=False, user="admin",
                password=PW, totp="", scope="fleet-update", label="fleet-manager"))
            st, doc, text = rest(a, "POST", "/fleet/nodes", {
                "url": b.url, "token": token_b, "tls_sha256": fp_b.upper(), "name": ""})
            assert st == 201 and doc["name"] == "line-b" and doc["status"] == "ok" and \
                doc["tls"] == "pinned" and doc["token"]["scope"] == "fleet-update", (st, doc)
            assert token_b not in text
            key_b = doc["key"]
            # ---- C over plain HTTP: only with the tick; monitor only
            token_c = "s2n_c_monitor_only_token"
            c.state.config.scoped_api_tokens.append(ScopedToken(
                id="00000000000000c9", name="fleet-a", sha256=auth.hash_token(token_c),
                scope="fleet-monitor"))
            st, doc, _t = rest(a, "POST", "/fleet/nodes", {"url": c.url, "token": token_c})
            assert st == 409 and doc["error"] == "plain_http", (st, doc)
            st, doc, _t = rest(a, "POST", "/fleet/nodes", {"url": c.url, "token": token_c,
                                                           "plain_http_trusted": True,
                                                           "may_install": False})
            assert st == 201 and doc["plain_http"] and not doc["may_install"] and \
                doc["can"]["install"] == "monitor-only", (st, doc)
            key_c = doc["key"]
            saved = json.load(open(a.state.store.path, encoding="utf-8"))
            assert [n["url"] for n in saved["fleet"]["nodes"]] == [b.url, c.url]
            assert saved["fleet"]["nodes"][0]["tls_sha256"] == fp_b and \
                saved["fleet"]["nodes"][1]["plain_http_trusted"] is True
            # ---- the view: no token in it
            st, doc, text = rest(a, "GET", "/fleet/nodes?fresh=1")
            assert st == 200 and [n["kind"] for n in doc["nodes"]] == ["self", "remote",
                                                                        "remote"], doc
            assert token_b not in text and token_c not in text and TOKEN not in text
            rows = {n["name"]: n for n in doc["nodes"]}
            assert rows["line-b"]["version"] == __version__ and \
                rows["line-b"]["ring"] == "main" and rows["line-c"]["token"]["scope"] == \
                "fleet-monitor", rows
            # ---- Check now: B checks (it may), C is skipped (monitor only)
            st, doc, _t = rest(a, "POST", "/fleet/actions", {"action": "check",
                                                             "nodes": [key_b, key_c]})
            assert st == 202, (st, doc)
            res = by_name(wait_action(a))
            assert res["line-b"][0] == "ok" and PATCH in res["line-b"][1], res
            assert res["line-c"] == ("skipped", "added monitor only"), res
            assert b.updates.offered()["latest"]["version"] == PATCH
            assert any(r["action"] == "update_check" and r["user"] == "api-token:fleet-manager"
                       for r in b.state.read_audit())
            # ---- Install: B installs it (the stand-in installer), C refused
            st, doc, _t = rest(a, "POST", "/fleet/actions", {
                "action": "install", "nodes": [key_b, key_c], "version": PATCH})
            assert st == 202, (st, doc)
            res = by_name(wait_action(a))
            assert res["line-b"] == ("ok", f"installing {PATCH}"), res
            assert res["line-c"][0] == "skipped", res
            b.run(b.updates.wait_installing())
            assert [r["version"] for r in fake.calls] == [PATCH], fake.calls
            audit_a = a.state.read_audit()
            for action in ("fleet_node_add", "fleet_check", "fleet_install"):
                assert any(r["action"] == action for r in audit_a), action
            assert any(r["action"] == "api_token_enroll" and r["detail"] ==
                       "fleet-manager:fleet-update" for r in b.state.read_audit())
            # ---- a new certificate on B: refused until confirmed
            b.unserve()
            b.serve(b_cert2)
            fp_b2 = sha256_of(b_cert2[0])
            st, doc, _t = rest(a, "GET", "/fleet/nodes?fresh=1")
            row = next(n for n in doc["nodes"] if n["key"] == key_b)
            assert row["status"] == "tls-changed" and row["fingerprint"] == fp_b2 and \
                row["pinned"] == fp_b and row["can"]["check"] == "offline", row
            st, doc, _t = rest(a, "POST", f"/fleet/nodes/{key_b}/certificate",
                               {"tls_sha256": "cd" * 32})
            assert st == 409 and doc["error"] == "tls_mismatch", (st, doc)
            st, doc, _t = rest(a, "POST", f"/fleet/nodes/{key_b}/certificate",
                               {"tls_sha256": fp_b2})
            assert st == 200, (st, doc)
            st, doc, _t = rest(a, "GET", "/fleet/nodes?fresh=1")
            row = next(n for n in doc["nodes"] if n["key"] == key_b)
            assert row["status"] == "ok" and row["pinned"] == fp_b2, row
            assert any(r["action"] == "fleet_node_certificate" for r in a.state.read_audit())
            # ---- the page (A's admin)
            browser = Browser(a.url)
            browser.login("admin", PW)
            st, _h, page = browser.get("/fleet")
            assert st == 200 and 'id="fleet-table"' in page and "Fleet updates" in page, st
            csrf = browser.csrf()
            import urllib.request
            req = urllib.request.Request(a.url + "/api/fleet/table",
                                         headers={"X-CSRF-Token": csrf})
            st, _h, table = browser._open(req)
            table = table.decode()
            assert st == 200 and "line-b" in table and "line-c" in table and \
                "monitor only" in table and "Fleet: monitor" in table, table[:3000]
            assert token_b not in table and token_c not in table
            st, _h, _b = browser.get("/api/fleet/table")   # (no CSRF header: refused)
            assert st == 403, st
            # the add dialog: step 1, then the fingerprint, then the token
            st, _h, step2 = browser.post("/api/fleet/add", {"url": d.url, "may_install": "1",
                                                            "step": "1"}, htmx=True)
            fp_d = sha256_of(d_cert[0])
            assert st == 200 and fp_d.upper()[:16] in step2.replace("<wbr>", "") and \
                'name="tls_sha256"' in step2, step2[:2000]
            st, _h, plain2 = browser.post("/api/fleet/add", {
                "url": c.url, "plain_http_trusted": "1", "step": "1"}, htmx=True)
            assert st == 200 and 'id="fleet-add-create" disabled' in plain2 and \
                "sent only over https://" in plain2, plain2[:3000]
            enrolled = len(c.state.config.scoped_api_tokens)
            st, _h, refused = browser.post("/api/fleet/add", {
                "url": c.url, "plain_http_trusted": "1", "step": "2", "how": "create",
                "user": "admin", "password": PW}, htmx=True)
            assert st == 400 and "sent only over https://" in refused, refused[:2000]
            assert len(c.state.config.scoped_api_tokens) == enrolled and not any(
                r["action"] in ("api_token_enroll", "fleet_enroll_failed")
                for r in c.state.read_audit()), "credentials went to an http:// node"
            fields = {"step": "2", "url": d.url, "may_install": "1", "tls_sha256": fp_d,
                      "how": "create", "user": "admin", "password": PW}
            st, _h, again = browser.post("/api/fleet/add", fields, htmx=True)
            assert st == 400 and "Tick that the fingerprint" in again, again[:2000]
            assert PW not in again
            real_add = a.state.fleet.add

            async def refused_add(**kw):
                raise FleetRefused("token-refused", "the node refused the token")
            a.state.fleet.add = refused_add
            try:
                st, _h, orphan = browser.post("/api/fleet/add", {**fields, "confirm": "1"},
                                              htmx=True)
            finally:
                a.state.fleet.add = real_add
            made = d.state.config.scoped_api_tokens[-1].name
            assert st == 400 and made.startswith("fleet-manager-") and made in orphan \
                and "revoke it there" in orphan, (made, orphan[:2000])
            assert any(r["action"] == "fleet_node_add_failed" and made in r["detail"]
                       for r in a.state.read_audit())
            st, _h, done = browser.post("/api/fleet/add", {**fields, "confirm": "1"}, htmx=True)
            assert st == 200 and "fleet-added" in done and "line-d" in done, done[:2000]
            assert PW not in done
            key_d = next("fleet:" + n.id for n in a.state.config.fleet.nodes
                         if n.url == d.url)
            assert [t.scope for t in d.state.config.scoped_api_tokens] == ["fleet-update"] * 2
            st, _h, _scan = browser.get("/api/fleet/scan-form")
            assert st == 403   # (no CSRF header)
            req = urllib.request.Request(a.url + "/api/fleet/scan-form",
                                         headers={"X-CSRF-Token": csrf})
            st, _h, scan = browser._open(req)
            assert st == 200 and b'name="cidr"' in scan, scan[:500]
            # ---- a rollout over D and B: D first fails, B is not asked
            gh_ok = d.run(d.updates.check())
            assert gh_ok.get("state") == "available", gh_ok

            # the monitor-only node can't be in a rollout (refused before anyone is asked)
            st, doc, _t = rest(a, "POST", "/fleet/actions", {
                "action": "rollout", "nodes": [key_c], "version": PATCH})
            assert st == 409 and doc["error"] == "not_eligible" and "monitor only" in \
                doc["nodes"][key_c], (st, doc)

            async def quick(_seconds):
                await asyncio.sleep(0.2)
            a.state.rollout.sleep = quick
            fake.calls.clear()
            st, doc, _t = rest(a, "POST", "/fleet/actions", {
                "action": "rollout", "nodes": [key_d, key_b], "version": PATCH,
                "canary": key_d, "batch": 1})
            assert st == 202 and doc["rollout"]["state"] == "running", (st, doc)
            end = time.monotonic() + 60
            while time.monotonic() < end:
                r = a.state.rollout.status()
                d_row = next(n for n in r["nodes"] if n["id"] == key_d)
                if d_row["state"] in ("asked", "installing"):
                    break
                time.sleep(0.1)
            assert d_row["state"] in ("asked", "installing"), r
            d.run(d.updates.wait_installing())
            d.updates._data["last"] = {"id": "1" * 16, "from": __version__, "to": PATCH,
                                       "state": "rolled-back", "detail": "x",
                                       "at": time.time() + 1}
            while time.monotonic() < end and a.state.rollout.running():
                time.sleep(0.1)
            r = a.state.rollout.status()
            states = {n["name"]: (n["state"], n["detail"]) for n in r["nodes"]}
            assert r["state"] == "failed" and states["line-d"][0] == "rolled-back" and \
                states["line-b"] == ("skipped", "not asked after line-d rolled back"), r
            assert [c["version"] for c in fake.calls] == [PATCH], fake.calls   # (D only)
            # (the record is written just after the rollout's state turns "failed")
            limit = time.monotonic() + 10
            while not any(x["action"] == "update_rollout_end" and "failed" in x["detail"]
                          for x in a.state.read_audit()) and time.monotonic() < limit:
                time.sleep(0.1)
            assert any(x["action"] == "update_rollout_end" and "failed" in x["detail"]
                       for x in a.state.read_audit())
            # ---- a remote node that is this node: asked once (as this node), and last
            st, doc, _t = rest(a, "POST", "/fleet/nodes", {"url": a.url, "token": TOKEN,
                                                           "plain_http_trusted": True,
                                                           "name": "me-again"})
            assert st == 201 and doc["same_as"] == "manager", (st, doc)
            key_me = doc["key"]
            rest(a, "POST", "/fleet/actions", {"action": "refresh",
                                               "nodes": ["f1ee7a0000000001", key_me]})
            res = wait_action(a)
            assert by_name(res)["me-again"][1].startswith("the same node as manager"), res
            rest(a, "POST", "/fleet/actions", {"action": "refresh", "nodes": [key_me, key_b]})
            res = wait_action(a)
            assert [n["key"] for n in res["nodes"]] == [key_b, key_me], res   # (this node last)
            assert rest(a, "DELETE", f"/fleet/nodes/{key_me}")[0] == 200
            # ---- remove C
            st, doc, _t = rest(a, "DELETE", f"/fleet/nodes/{key_c}")
            assert st == 200 and doc["deleted"] == key_c
            assert [n.url for n in a.state.config.fleet.nodes] == [b.url, d.url]
            st, doc, _t = rest(a, "DELETE", f"/fleet/nodes/{key_c}")
            assert st == 404, (st, doc)
            # ---- operators and scoped tokens don't reach the fleet's routes
            st, doc, _t = rest(b, "GET", "/fleet/nodes", token=token_b)
            assert st == 403, (st, doc)
        finally:
            for n in reversed(nodes):
                n.close()
            shutil.rmtree(tmp, ignore_errors=True)
    print("nodes: B added by REST only with its certificate confirmed (409 with the "
          "fingerprint, a wrong one, a wrong token) and a token B made by the enrolment; C "
          "over HTTP only with the tick, monitor only; no token in GET /fleet/nodes; Check "
          "now and Install reach B (the stand-in installer gets the release), C skipped; a "
          "new certificate on B: tls-changed until confirmed by REST; the page, its table "
          "(the CSRF header), the add dialog's steps (D added, its token made there); a "
          "rollout over D and B stops when D is rolled back (B not asked); C removed; the "
          "audit lines on both sides  OK")


# ---------------------------------------------------------------------------- cluster nodes
def test_cluster_nodes():
    """A cluster node: the signed cluster calls (a stand-in cluster here), and the routes a
    node of 3.5.0 has for them (POST /api/cluster/update/check, .../approve)."""
    from tests._asgi import App
    from tests.cluster.test_cluster_rollout_routes import KEY, peer_post

    from ser2netweb.engine.cluster import ACTOR_FIELD, ACTOR_NODE_FIELD, KEY_HEADER, key_header
    from ser2netweb.updates import fleet as F
    from ser2netweb.updates import rollout as R

    old = __version__
    new_peer = {"id": "9ee0000000000001", "name": "peer-new", "version": old,
                "caps": ["control", "edit", "updates", R.CAP, F.PEER_CAP],
                "updates": {"mode": "auto", "state": "available", "latest": PATCH,
                            "kind": "patch", "restarts": True, "peer_install": True,
                            "peer_manage": True, "approval": True, "auto": "approval-needed",
                            "install": "idle", "ring": "early", "ring_wait_days": 0}}
    old_peer = {"id": "9ee0000000000002", "name": "peer-34", "version": old,
                "caps": ["control", "edit", "updates", R.CAP],
                "updates": {"mode": "notify", "state": "available", "latest": PATCH,
                            "kind": "patch", "restarts": False, "peer_install": False,
                            "install": "idle",
                            "how": {"kind": "docker", "label": "Docker container",
                                    "commands": ["docker compose pull",
                                                 "docker compose up -d"]}}}
    payloads = {"10.0.0.2": new_peer, "10.0.0.3": old_peer}
    posted = []
    cfg = {"instance_id": "c0ffee0000000002",
           "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                      "role": "admin", "pwd_version": 1}],
           "cluster": {"enabled": True, "key": KEY, "discovery": False},
           "updates": {"mode": "notify", "sources": [{"kind": "github"}]}}
    with App(cfg) as a:
        c = a.state.cluster
        targets = [{"ip": ip, "port": 8080, "scheme": "http", "source": "manual"}
                   for ip in payloads]

        async def fetch_peer(t, timeout=2.5):
            return payloads[t["ip"]]

        async def post_peer(t, path, fields, timeout=6.0, actor="", *, signed=False):
            posted.append((t["ip"], path, dict(fields), actor, signed))
            return {"ok": True, "checked": True, "state": "available", "latest": PATCH,
                    "at": time.time()}
        c.all_targets = lambda: targets
        c.fetch_peer, c.post_peer = fetch_peer, post_peer
        c.peer_state = lambda t: {"auth": "v2", "problem": "", "previous_key": False}
        c.forget = lambda t=None: None
        rows = {r["name"]: r for r in a.loop.run_until_complete(a.state.fleet.survey())}
        assert rows["peer-new"]["can"] == {"refresh": "", "check": "", "approve": "",
                                           "install": ""}, rows["peer-new"]
        assert rows["peer-34"]["can"] == {"refresh": "", "check": "no-manage",
                                          "approve": "no-manage", "install": "by-hand"}, \
            rows["peer-34"]["can"]
        assert rows["peer-34"]["how"]["commands"] == ["docker compose pull",
                                                      "docker compose up -d"]
        assert rows["peer-new"]["ring"] == "early" and rows["peer-new"]["seen_at"]
        keys = [rows["peer-new"]["key"], rows["peer-34"]["key"]]

        def act(action, version=""):
            posted.clear()
            a.loop.run_until_complete(a.state.fleet.act(action, keys, version=version,
                                                        by="admin", ip="10.9.9.9"))
            a.loop.run_until_complete(a.state.fleet.wait())
            return by_name(a.state.fleet.status())
        res = act("check")
        assert posted == [("10.0.0.2", F.CHECK_PATH, {}, "admin", True)], posted
        assert res["peer-new"][0] == "ok" and res["peer-34"][0] == "skipped", res
        res = act("approve", PATCH)
        assert posted == [("10.0.0.2", F.APPROVE_PATH, {"version": PATCH, "approve": "1"},
                           "admin", True)], posted
        res = act("install")
        (ip, path, fields, actor, signed), = posted
        assert (ip, path, fields["version"], fields["force"], signed) == (
            "10.0.0.2", R.PEER_PATH, PATCH, "0", True) and len(fields["rollout"]) == 16
        assert res["peer-34"] == ("skipped", "it does not install an update by itself: run "
                                  "its command: docker compose pull && docker compose up -d"), res
        audit = [r for r in a.state.read_audit() if r["action"].startswith("fleet_")]
        assert [r["action"] for r in reversed(audit)] == ["fleet_check", "fleet_approve",
                                                          "fleet_install"], audit
    # the receiving node's routes
    with FakeGitHub() as gh:
        gh.publish(PATCH)
        fields = {ACTOR_FIELD: "alice", ACTOR_NODE_FIELD: "plant-a"}
        cfg2 = {**cfg, "instance_id": "c0ffee0000000002"}
        with App(cfg2) as a:
            a.state.updates.api = a.state.updates.site = gh.url
            st, _h, text = a.call("POST", F.CHECK_PATH, fields=fields,
                                  headers={KEY_HEADER: key_header(KEY)})
            assert st == 403 and json.loads(text)["reason"] == "signed-only", (st, text)
            st, out, ok = peer_post(a, fields, path=F.CHECK_PATH)
            assert st == 400 and ok and out["error"] == "not-allowed", (st, out)
            a.state.config.updates.allow_peer_install = True
            st, out, ok = peer_post(a, fields, path=F.CHECK_PATH)
            assert st == 200 and ok and out["ok"] and out["checked"] and \
                out["latest"] == PATCH, (st, out)
            assert any(r["action"] == "update_check" and "asked by alice@plant-a" in r["detail"]
                       and r["user"] == "alice@plant-a" for r in a.state.read_audit())
            st, out, ok = peer_post(a, {**fields, "version": PATCH}, path=F.APPROVE_PATH)
            assert st == 400 and out["error"] == "not-auto", (st, out)
            st, out, ok = peer_post(a, {**fields, "version": "3.5"}, path=F.APPROVE_PATH)
            assert st == 400 and out["error"] == "invalid", (st, out)

    print("cluster nodes: Check now, Approve and Install through the signed cluster calls to "
          "a node that takes them (3.5.0, peer_manage); one before 3.5.0 or that does not is "
          "skipped, one that does not install by itself shows its command; the receiving "
          "node: signed requests only, only with allow_peer_install, audited with who asked  OK")


# ---------------------------------------------------------------------------- rings note
def test_ring_note():
    def row(version, ring, online=True):
        return {"online": online, "version": version, "updates": {"ring": ring}}
    v, newer = __version__, PATCH
    assert cluster_routes.ring_ahead([row(v, "main"), row(newer, "early")]) == {
        "main": v, "early": [newer]}
    assert cluster_routes.ring_ahead([row(v, "main"), row(v, "main"), row(newer, "early"),
                                      row(v, "early")]) == {"main": v, "early": [newer]}
    assert cluster_routes.ring_ahead([row(v, "main"), row(newer, "main")]) is None
    assert cluster_routes.ring_ahead([row(newer, "main"), row(v, "early")]) is None
    assert cluster_routes.ring_ahead([row(v, "main"), row(v, "early")]) is None
    assert cluster_routes.ring_ahead([row(v, "main"), row(newer, "early", online=False)]) \
        is None
    templates = make_templates()
    page = templates.env.get_template("_cluster_body.html").render(
        nodes=[], notes={"copies": [], "shared": [], "other_key": [], "legacy": [],
                         "versions": [], "ahead": {"main": v, "early": [newer]}},
        base="", can_edit=False, discovery_error="", rollout_ui=None)
    assert 'id="cluster-ring-ahead"' in page and newer in page and \
        "run different versions" not in page, page
    print("the fleet view: versions that differ only because the early ring is ahead get a "
          "note instead of the warning to upgrade every node  OK")


def main():
    test_config()
    test_restore_keeps_nodes()
    test_requests()
    test_scan()
    test_ring_note()
    test_cluster_nodes()
    test_nodes()
    print("\nPASS: the Fleet updates page")


if __name__ == "__main__":
    main()
