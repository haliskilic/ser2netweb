"""The traffic history of other nodes, read through this one (#204: web/routes/history_nodes.py,
the signed streamed answers of engine/cluster.py, updates/fleetnet.py open_stream).

Real nodes in this process (uvicorn on 127.0.0.1, an event loop each), with the histories of
tests/_history_data.py in their data folders:
  A  the node a user works on: users admin / op / view, tokens of each kind; the LAN cluster
     on (manual peers, no discovery) with B and D, and the remote nodes C and F;
  B  a cluster node (3.6.0) that owns lines;
  C  a remote node of Fleet updates over HTTPS (its certificate pinned on A), with a token
     for A that has the scopes Fleet: monitor and History: read;
  D  a cluster node of 3.5.0 (a stand-in that signs its answers as one but has no history);
  F  a remote node of 3.5.0 over plain HTTP (trusted), a stand-in.

Checked:
  * a cluster node's line through A: the events with their bytes for an operator and a
    History: read token, without them for a viewer (A's session or token) - and B applies
    its rules itself (a signed call that says "viewer" gets no content, a search in the
    traffic 403); B's audit log names "cluster-peer:<A>/<user>" for a download; a request
    that is not signed is refused;
  * downloads stream through A: the same bytes as B's (and C's) own download; one that B
    produces slowly reaches the client piece by piece (the first piece is there while B
    still works); a signed stream that is cut off or altered is refused (PeerStream);
  * a node before 3.6.0: "history needs 3.6 on <node>" (501 old_node), in the overview and
    on its line's page;
  * a remote node: with History: read on its token an operator here sees the traffic, a
    viewer here does not although the token could; its scopes changed on C to Fleet:
    monitor alone (in place, PATCH /scoped-tokens): A answers forbidden;
  * the overview: every node and line (A, B, C; D and F as old), deleted lines marked;
    the session search across nodes (address, kind, user, nodes=local, limit); an
    open-access visitor sees this node only.

Run: python3 tests/history/test_history_nodes.py (binds addresses on 127.0.0.1: run it in a network
namespace, as the full suite)
"""
import asyncio
import contextlib
import http.client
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
import urllib.error
import urllib.parse
import urllib.request

import uvicorn
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import _close_loggers
from tests._pki import TestCA
from tests._server import Browser, free_port

from tests import _history_data as data

from ser2netweb.config import AppConfig, ClusterSettings, ConfigStore
from ser2netweb.engine import cluster as cl
from ser2netweb.history.segment import read_manifest, write_manifest
from ser2netweb.state import LOG_STDOUT_ENV, AppState
from ser2netweb.web import auth
from ser2netweb.web.server import build_app

os.environ.setdefault(LOG_STDOUT_ENV, "off")
KEY = "cluster-key-of-the-history-test"
PW = "history-nodes-pass-1"
ADMIN = "s2n_history_nodes_admin_token"
TOKENS = {"viewer": "s2n_hn_viewer_token", "operator": "s2n_hn_operator_token",
          "reader": "s2n_hn_history_read_token"}
C_READER = "s2n_c_token_for_a_monitor_history"
C_ROLE = {"viewer": "s2n_c_pasted_viewer_token", "operator": "s2n_c_pasted_operator_token"}
IDS = {"a": "a1a1a1a1a1a1a1a1", "b": "b2b2b2b2b2b2b2b2", "c": "c3c3c3c3c3c3c3c3",
       "d": "d4d4d4d4d4d4d4d4"}
K = data.MAPPING_KEY
GONE = "m-a00000000077"


def users():
    return [{"username": u, "password_hash": auth.hash_password(PW), "role": r,
             "pwd_version": 1} for u, r in (("admin", "admin"), ("op", "operator"),
                                            ("view", "viewer"))]


def line_configs():
    return {"mappings": [{"id": data.MAPPING_ID, "name": "PLC-1", "enabled": False,
                          "serial": {"port": "/dev/s2n-hn-1"}, "network": {"port": 47201}},
                         {"id": data.GATEWAY_ID, "name": "Modbus-GW", "enabled": False,
                          "serial": {"port": "/dev/s2n-hn-2"},
                          "network": {"port": 47202, "protocol": "modbus"}}],
            "can_buses": [{"id": data.BUS_ID, "name": "bench", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "hn"}}]}


class Node:
    """A ser2netweb in this process: its web UI on 127.0.0.1 (uvicorn on an event loop of
    its own), TLS when given a certificate, the histories of _history_data when `fill`."""

    def __init__(self, name, port, *, iid, tls=None, more=None, fill=False):
        self.port, self.tls, self.name = port, tls, name
        self.tmp = tempfile.mkdtemp(prefix="s2n-hn-")
        cfg = {"instance_id": iid, "secret_key": secrets.token_hex(16),
               "admin_ui": {"bind_ip": "127.0.0.1", "port": port, "node_name": name,
                            **({"tls_enabled": True} if tls else {})},
               "users": users(), "api_token_hash": auth.hash_token(ADMIN),
               "api_token_role": "admin", **(more or {})}
        self.state = AppState(ConfigStore(os.path.join(self.tmp, "config.json")),
                              AppConfig.from_dict(cfg))
        self.lines: list[str] = []   # (what it logged)
        log = self.state.log
        self.state.log = lambda msg: (self.lines.append(msg), log(msg))[1]
        if fill:
            folder = self.state.history.folder
            data.build_all(folder)
            data.build_mapping(folder)   # (again: renamed to a line that is gone)
            os.rename(os.path.join(folder, K), os.path.join(folder, GONE))
            man = read_manifest(os.path.join(folder, GONE))
            write_manifest(os.path.join(folder, GONE), {**man, "key": GONE,
                                                        "label": "Old-PLC", "deleted": True})
            data.build_mapping(folder)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        extra = {"ssl_certfile": tls[0], "ssl_keyfile": tls[1]} if tls else {}
        self.server = uvicorn.Server(uvicorn.Config(
            build_app(self.state), host="127.0.0.1", port=port, lifespan="off",
            log_config=None, log_level="warning", access_log=False, **extra))
        self.serving = asyncio.run_coroutine_threadsafe(self.server.serve(), self.loop)
        end = time.monotonic() + 15
        while not self.server.started:
            assert time.monotonic() < end and not self.serving.done(), "the node did not start"
            time.sleep(0.05)

    @property
    def url(self):
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}"

    def run(self, coro, timeout=60.0):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self):
        with contextlib.suppress(Exception):
            self.run(self.state.fleet.stop_task())
        self.server.should_exit = True
        with contextlib.suppress(Exception):
            self.serving.result(15)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.tmp, ignore_errors=True)


def _ctx():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE   # (the test's own nodes)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def rest(node, method, path, token=ADMIN, body=None, raw=False):
    req = urllib.request.Request(
        f"{node.url}/api/v1{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=60, context=_ctx())
    except urllib.error.HTTPError as e:
        r = e
    content = r.read()
    if raw:
        return r.status, content, {k.lower(): v for k, v in r.headers.items()}
    try:
        return r.status, json.loads(content.decode())
    except ValueError:
        return r.status, content.decode("utf-8", "replace")


def ui(browser, path):
    st, _h, body = browser._open(urllib.request.Request(
        browser.base + path, headers={"Accept": "application/json"}))
    text = body.decode("utf-8", "replace")
    try:
        return st, json.loads(text)
    except ValueError:
        return st, text


def data_events(doc):
    return [e for e in doc.get("events", []) if "dir" in e]


class OldPeer:
    """A cluster node of 3.5.0: it checks signed requests and signs its answers as one does,
    answers /api/cluster/local without the cap "history", and knows no /api/cluster/history."""

    def __init__(self, iid, name="old-d"):
        cfg = AppConfig()
        cfg.instance_id = iid
        cfg.cluster = ClusterSettings(enabled=True, key=KEY, discovery=False)
        self.node = cl.ClusterDiscovery(cfg, lambda m: None)
        self.iid, self.name = iid, name
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                path, _sep, query = self.path.partition("?")
                a = outer.node.check_request(self.command, urllib.parse.unquote(path), query,
                                             body, self.headers, "127.0.0.1")
                if not a.ok:
                    status, doc = 403, {"error": "forbidden", "reason": a.reason}
                elif path == "/api/cluster/local":
                    status, doc = 200, {
                        "id": outer.iid, "name": outer.name, "ip": "127.0.0.1",
                        "port": outer.port, "scheme": "http", "version": "3.5.0",
                        "caps": ["control", "edit", "live-settings", "can", "updates",
                                 "rollout", "update-rings", "fleet"],
                        "uptime_s": 5, "mapping_count": 1, "running_count": 0,
                        "mappings": [{"id": "d00000000001", "name": "old-line",
                                      "enabled": True, "kind": "TCP", "endpoint": ":4001",
                                      "serial": "/dev/x", "state": "stopped",
                                      "client_count": 0}]}
                else:
                    status, doc = 404, {"detail": "Not Found"}
                raw = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header(cl.AUTH_HEADER, outer.node.reply_auth(a, status, raw))
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = handle_one

            def log_message(self, *args):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class OldRemote:
    """A remote node of 3.5.0 over plain HTTP: health, info (no feature traffic-history),
    no update check (404)."""

    def __init__(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/v1/health":
                    status, doc = 200, {"status": "ok", "mappings": 1}
                elif self.path == "/api/v1/info":
                    status, doc = 200, {"version": "3.5.0", "api": "1.9.0", "name": "old-f",
                                        "id": "f6f6f6f6f6f6f6f6",
                                        "features": ["fleet", "updates"],
                                        "caller": {"role": "viewer", "scope": "fleet-monitor"}}
                else:
                    status, doc = 404, {"detail": "Not Found"}
                raw = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


# ---------------------------------------------------------------------------- unit checks
def test_signed_stream():
    """StreamSigner / PeerStream: the data as sent; every frame's signature is checked
    before its data is given out (an altered frame never is); an answer cut off, or signed
    for another request, node or key, is refused."""
    import io

    def frames(parts, key=KEY, nonce="ab" * 16, responder="node-b"):
        s = cl.StreamSigner(key, nonce, responder)
        out = [s.frame(cl.FRAME_HEAD, b'{"media_type": "text/csv"}')]
        for p in parts:
            out.append(s.frame(cl.FRAME_DATA, p))
            out.append(s.frame(cl.FRAME_KEEP))
        out.append(s.end())
        return out

    def stream(raw):
        return cl.PeerStream(io.BytesIO(bytes(raw)), KEY, "ab" * 16, "node-b")

    def read_all(ps, out=None):
        out = [] if out is None else out
        ps.read_head()
        while (piece := ps.read()) is not None:
            if piece:
                out.append(piece)
        return out

    good = frames([b"one", b"two", b"three"])
    assert read_all(stream(b"".join(good))) == [b"one", b"two", b"three"]
    # a byte of the second data frame altered: the first comes, the second never does
    altered = bytearray(b"".join(good))
    at = len(b"".join(good[:3])) + 6          # (frames: H, D one, K, D two ...)
    altered[at] ^= 0x01
    got: list = []
    try:
        read_all(stream(altered), got)
        raise AssertionError("an altered frame was taken")
    except OSError:
        assert got == [b"one"], got
    for broken in (b"".join(good)[:-3], b"".join(good[:-1]),        # cut, no end frame
                   b"".join(frames([b"one"], nonce="cd" * 16)),
                   b"".join(frames([b"one"], key="another key")),
                   b"".join(frames([b"one"], responder="x")),
                   b"".join(good[:1] + good[3:])):                  # a frame left out
        try:
            read_all(stream(broken))
            raise AssertionError("a broken stream was taken")
        except OSError:
            pass
    print("signed streams: the data as sent; each frame checked before its data is given "
          "out (an altered one never is); cut off, a frame left out, or signed for another "
          "request, node or key: refused  OK")


def test_openapi_and_scope():
    """OpenAPI describes every call of history_nodes and the tokens with scopes; /info has
    the feature history-fleet; History: read reaches the other nodes' reading calls, the
    overview and the search, nothing else."""
    from tests._asgi import App

    from ser2netweb.web.routes import history_nodes as hn

    with App({"users": users(), "api_token_hash": auth.hash_token(ADMIN),
              "api_token_role": "admin"}) as a:
        st, _h, text = a.call("GET", "/api/v1/openapi.json")
        paths = json.loads(text)["paths"]
        for method, path, _name in hn.CALLS:
            assert method.lower() in paths["/history" + path], (method, path)
        # the query of the calls passed on, and what passing on adds (3.6.1)
        node_events = paths["/history/nodes/{node}/{key}/events"]["get"]
        assert {"from", "session", "qhex", "order", "limit"} <= {
            p["name"] for p in node_events["parameters"]}, node_events["parameters"]
        node_export = paths["/history/nodes/{node}/{key}/export"]["get"]
        assert "format" in {p["name"] for p in node_export["parameters"]}
        for one in (node_events, node_export, paths["/history/nodes/{node}"]["get"]):
            assert {"413", "501", "502"} <= set(one["responses"]), one["responses"]
        assert "501" in paths["/history/{key}/export"]["get"]["responses"]
        responses = json.loads(text)["components"]["responses"]
        assert {"ReplyTooLarge", "Unavailable", "BadGateway"} <= set(responses)
        assert "get" in paths["/scoped-tokens"] and "patch" in paths["/scoped-tokens/{tid}"]
        st, _h, text = a.call("GET", "/api/v1/info",
                              headers={"Authorization": f"Bearer {ADMIN}"})
        assert "history-fleet" in json.loads(text)["features"], text
    allow = auth.scope_allows
    for path in ("/api/v1/history/overview", "/api/v1/history/search",
                 f"/api/v1/history/nodes/{IDS['b']}", f"/api/v1/history/nodes/{IDS['b']}/{K}",
                 f"/api/v1/history/nodes/fleet:{IDS['c']}/{K}/events",
                 f"/api/v1/history/nodes/{IDS['b']}/{data.BUS_KEY}/export",
                 f"/api/v1/history/nodes/{IDS['b']}/{K}/sessions",
                 f"/api/v1/history/nodes/{IDS['b']}/{K}/verify"):
        assert allow("history-read", "GET", path), path
        assert not allow("history-read", "POST", path), path
        assert not allow("fleet-monitor", "GET", path), path
    for path in (f"/api/v1/history/nodes/{IDS['b']}/{K}/settings",
                 f"/api/v1/history/nodes/{IDS['b']}/x-1/events", "/api/v1/history/settings",
                 "/api/v1/history/nodes/a/b/c/d", "/api/v1/history/overview/x"):
        assert not allow("history-read", "GET", path), path
    assert auth.scopes_allow(("fleet-monitor", "history-read"), "GET", "/api/v1/status")
    assert auth.scopes_allow(("fleet-monitor", "history-read"), "GET", "/api/v1/history")
    assert not auth.scopes_allow(("fleet-monitor", "history-read"), "GET", "/api/v1/mappings")
    # the replays of the history (/api/v1/replays, 3.6.0) are no scope's, alone or together:
    # their port gives the recorded traffic to whoever connects (operator and admin tokens)
    every = tuple(auth.SCOPE_LABELS)
    for method, path in (("GET", "/api/v1/replays"), ("GET", "/api/v1/replays/r1"),
                         ("POST", "/api/v1/replays/r1/stop"),
                         ("POST", f"/api/v1/history/{K}/replay")):
        assert not auth.scopes_allow(every, method, path), (method, path)
        assert not any(allow(s, method, path) for s in every), (method, path)
    print("OpenAPI describes every call of the other nodes' history and the tokens with "
          "scopes; /info: history-fleet; History: read reaches those reading calls only  OK")


# ---------------------------------------------------------------------------- the nodes
def start_nodes():
    tmp = tempfile.mkdtemp(prefix="s2n-hn-pki-")
    ca = TestCA(tmp)
    c_cert = ca.issue(tmp, "c", ["127.0.0.1"], self_signed=True)
    nodes = {}
    d = OldPeer(IDS["d"])
    f = OldRemote()
    b = Node("node-b", free_port(), iid=IDS["b"], fill=True, more={
        "cluster": {"enabled": True, "key": KEY, "discovery": False}, **line_configs()})
    c = Node("node-c", free_port(), iid=IDS["c"], tls=c_cert, fill=True, more={
        "scoped_api_tokens": [{"id": "00000000000000e1", "name": "for-a",
                               "sha256": auth.hash_token(C_READER),
                               "scopes": ["fleet-monitor", "history-read"],
                               "created": 1, "expires": 0}],
        # tokens without scopes, as 3.5 pasted them (monitor only / with install)
        "api_tokens": [{"id": "00000000000000e2", "name": "fleet-viewer", "role": "viewer",
                        "sha256": auth.hash_token(C_ROLE["viewer"]), "created": 1,
                        "expires": 0},
                       {"id": "00000000000000e3", "name": "fleet-operator",
                        "role": "operator", "sha256": auth.hash_token(C_ROLE["operator"]),
                        "created": 1, "expires": 0}], **line_configs()})
    a = Node("node-a", free_port(), iid=IDS["a"], more={
        "cluster": {"enabled": True, "key": KEY, "discovery": False,
                    "peers": [f"127.0.0.1:{b.port}", f"127.0.0.1:{d.port}"]},
        "api_tokens": [{"id": "00000000000000a1", "name": "viewer", "role": "viewer",
                        "sha256": auth.hash_token(TOKENS["viewer"]), "created": 1, "expires": 0},
                       {"id": "00000000000000a2", "name": "operator", "role": "operator",
                        "sha256": auth.hash_token(TOKENS["operator"]), "created": 1,
                        "expires": 0}],
        "scoped_api_tokens": [{"id": "00000000000000a3", "name": "collector",
                               "sha256": auth.hash_token(TOKENS["reader"]),
                               "scopes": ["history-read"], "created": 1, "expires": 0}]})
    nodes.update(a=a, b=b, c=c, d=d, f=f, tmp=tmp, c_cert=c_cert)
    # C and F as remote nodes of A (C's certificate pinned, F over trusted plain HTTP)
    import hashlib
    with open(c_cert[0], encoding="ascii") as fh:
        fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read())).hexdigest()
    st, doc = rest(a, "POST", "/fleet/nodes", body={"url": c.url, "token": C_READER,
                                                     "tls_sha256": fp, "may_install": False})
    assert st == 201 and doc["token"]["scope"] == "fleet-monitor", (st, doc)
    nodes["c_key"] = doc["key"]
    st, doc = rest(a, "POST", "/fleet/nodes", body={"url": f.url, "token": "s2n_old_f_token",
                                                     "plain_http_trusted": True,
                                                     "may_install": False})
    assert st == 201, (st, doc)
    nodes["f_key"] = doc["key"]
    return nodes


def stop_nodes(nodes):
    for k in ("a", "b", "c"):
        if k in nodes:
            nodes[k].close()
    for k in ("d", "f"):
        if k in nodes:
            nodes[k].close()
    shutil.rmtree(nodes.get("tmp", ""), ignore_errors=True)


def sessions_of(a):
    out = {}
    for user in ("admin", "op", "view"):
        b = Browser(a.url)
        b.login(user, PW)
        out[user] = b
    return out


def test_cluster(n, browsers):
    a, b = n["a"], n["b"]
    base = f"/history/nodes/{IDS['b']}/{K}"
    # ---- the roles here: operator and History: read see the bytes, a viewer does not
    for who, token in (("operator", TOKENS["operator"]), ("reader", TOKENS["reader"]),
                       ("admin", ADMIN), ("viewer", TOKENS["viewer"])):
        st, doc = rest(a, "GET", f"{base}/events?limit=500&text=1", token)
        assert st == 200, (who, st, doc)
        sees = who != "viewer"
        evs = data_events(doc)
        assert evs and all(("hex" in e) == sees for e in evs), who
        assert (data.SECRET.decode() in json.dumps(doc)) == sees and doc["content"] == sees, who
        assert any(e["type"] == "line_event" for e in doc["events"]), who
        st, doc = rest(a, "GET", f"{base}/events?q=secret", token)
        assert st == (200 if sees else 403), (who, st, doc)
        st, _d = rest(a, "GET", f"{base}/export?format=csv", token)
        assert st == (200 if sees else 403), (who, st)
        st, text = rest(a, "GET", f"{base}/export?format=sessions-csv", token)
        assert st == 200 and "10.0.0.5:51234" in text and data.SECRET.decode() not in text, who
    for user, browser in browsers.items():
        st, doc = ui(browser, f"/api{base}/events?limit=500&text=1")
        sees = user != "view"
        assert st == 200 and all(("hex" in e) == sees for e in data_events(doc)), (user, st)
        st, doc = ui(browser, f"/api{base}")
        assert st == 200 and doc["label"] == "PLC-1" and doc["content"] == sees, (user, doc)
        st, doc = ui(browser, f"/api{base}/sessions")
        assert st == 200 and {s["peer"] for s in doc["sessions"]} >= {"10.0.0.5:51234"}, doc
        st, doc = ui(browser, f"/api{base}/verify")
        assert st == 200 and doc["status"] == "verified", doc
    # ---- B applies its own rules: a signed call that says "viewer" gets no bytes
    target = a.state.cluster.find_target("127.0.0.1", b.port)
    fields = [("op", "events"), ("key", K), ("query", "limit=500"), ("_actor_role", "viewer"),
              ("_actor_scope", "")]
    got = a.run(a.state.cluster.post_peer(target, "/api/cluster/history", fields,
                                          actor="someone", signed=True))
    assert got["status"] == 200 and not any("hex" in e for e in got["body"]["events"]), got
    got = a.run(a.state.cluster.post_peer(target, "/api/cluster/history", [
        ("op", "events"), ("key", K), ("query", "q=secret"), ("_actor_role", "viewer")],
        actor="someone", signed=True))
    assert got["status"] == 403, got
    # ... and an operator (as A says) does
    got = a.run(a.state.cluster.post_peer(target, "/api/cluster/history", [
        ("op", "events"), ("key", K), ("query", "limit=500"), ("_actor_role", "operator")],
        actor="someone", signed=True))
    assert any("hex" in e for e in got["body"]["events"]), got
    # ---- no signature, no history (the raw key of 2.8 neither)
    for headers in ({}, {cl.KEY_HEADER: cl.key_header(KEY)}):
        req = urllib.request.Request(f"{b.url}/api/cluster/history", method="POST",
                                     data=b"op=lines", headers=headers)
        try:
            urllib.request.urlopen(req, timeout=20)
            raise AssertionError("an unsigned history request was answered")
        except urllib.error.HTTPError as e:
            assert e.code == 403, e.code
    # ---- B's audit log names A's user for a download
    st, _d = rest(a, "GET", f"{base}/export?format=csv", TOKENS["operator"])
    rec = [r for r in b.state.read_audit() if r["action"] == "history_export"]
    assert rec and rec[0]["user"] == "cluster-peer:node-a/api-token:operator", rec[:2]
    rec_a = [r for r in a.state.read_audit() if r["action"] == "api_history_export"]
    assert rec_a and rec_a[0]["detail"].startswith(f"node-b: {K} csv"), rec_a[:2]
    print("a cluster node's line through this node: operators, admins and History: read "
          "see the bytes, viewers (session or token) not; the owning node applies its rules "
          "to the user and role sent (signed), refuses unsigned and raw-key requests, and "
          "audits the download as cluster-peer:<node>/<user>  OK")


def test_downloads(n, browsers):
    a, b, c = n["a"], n["b"], n["c"]
    # ---- the same bytes as the owning node's own download
    st, direct, _h = rest(b, "GET", f"/history/{K}/export?format=csv", raw=True)
    st2, through, h = rest(a, "GET", f"/history/nodes/{IDS['b']}/{K}/export?format=csv",
                           TOKENS["operator"], raw=True)
    assert st == st2 == 200 and direct == through and len(direct) > 500, (st, st2)
    assert "attachment" in h.get("content-disposition", "") and \
        h.get("content-type", "").startswith("text/csv"), h
    st, gz, h = rest(a, "GET", f"/history/nodes/{IDS['b']}/{K}/export?format=csv&gzip=1",
                     TOKENS["operator"], raw=True)
    import gzip as _gz
    assert st == 200 and _gz.decompress(gz) == direct and h["content-type"] == \
        "application/gzip", h
    st, direct_c, _h = rest(c, "GET", f"/history/{K}/export?format=csv", raw=True)
    st2, through_c, _h = rest(a, "GET", f"/history/nodes/{n['c_key']}/{K}/export?format=csv",
                              TOKENS["operator"], raw=True)
    assert st == st2 == 200 and direct_c == through_c, (st, st2)
    # ---- streamed, not held: B's download waits after its first piece until the client
    # here has that piece through A
    from ser2netweb.history import export as hx
    real = hx.iter_export
    go = threading.Event()

    def slow(reader, fmt, *args, **kwargs):
        if fmt != "jsonl":
            return real(reader, fmt, *args, **kwargs)

        def gen():
            yield b"FIRST-PIECE " * 2000 + b"\n"
            go.wait(30)
            yield b"LAST-PIECE\n"
        return gen()

    hx.iter_export = slow
    try:
        conn = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
        conn.request("GET", f"/api/v1/history/nodes/{IDS['b']}/{K}/export?format=jsonl",
                     headers={"Authorization": f"Bearer {TOKENS['operator']}"})
        resp = conn.getresponse()
        assert resp.status == 200, resp.status
        got = b""
        end = time.monotonic() + 20
        while b"FIRST-PIECE" not in got and time.monotonic() < end:
            got += resp.read1(65536)
        assert b"FIRST-PIECE" in got and not go.is_set(), "the first piece did not come first"
        go.set()
        got += resp.read()
        assert got.endswith(b"LAST-PIECE\n") and got.count(b"FIRST-PIECE") == 2000, len(got)
        conn.close()
    finally:
        hx.iter_export = real
        go.set()
    print("downloads through this node: the same bytes as the owning node's (cluster and "
          "remote, gzip too), with its file name; passed on piece by piece while the owning "
          "node still produces them  OK")


def test_old_nodes(n, browsers):
    a = n["a"]
    for node, name in ((IDS["d"], "old-d"), (n["f_key"], "old-f")):
        st, doc = rest(a, "GET", f"/history/nodes/{node}/{K}/events", TOKENS["operator"])
        assert st == 501 and doc == {"error": "old_node",
                                     "detail": f"history needs 3.6 on {name}"}, (st, doc)
        st, _d = rest(a, "GET", f"/history/nodes/{node}/{K}/export?format=csv",
                      TOKENS["operator"])
        assert st == 501, st
    st, _h, page = browsers["view"].get(f"/history/nodes/{IDS['d']}/m-d00000000001")
    assert st == 200 and "History needs 3.6 on old-d." in page, (st, page[:500])
    st, _h, page = browsers["view"].get("/api/cluster/status")
    assert f"/history/nodes/{IDS['b']}/{K}" in page, page[:300]
    print("a node before 3.6.0 (cluster or remote): \"history needs 3.6 on <node>\" (501 "
          "old_node), on its line's page too; the cluster panel links a node's lines to "
          "their history  OK")


def test_remote(n, browsers):
    a, c = n["a"], n["c"]
    base = f"/history/nodes/{n['c_key']}/{K}"
    for who, token in (("operator", TOKENS["operator"]), ("viewer", TOKENS["viewer"])):
        st, doc = rest(a, "GET", f"{base}/events?limit=500&text=1", token)
        sees = who == "operator"
        assert st == 200 and all(("hex" in e) == sees for e in data_events(doc)), (who, st)
        assert (data.SECRET.decode() in json.dumps(doc)) == sees, who
        st, _d = rest(a, "GET", f"{base}/export?format=jsonl", token)
        assert st == (200 if sees else 403), (who, st)
    st, doc = ui(browsers["view"], f"/api{base}/events?limit=500")
    assert st == 200 and not any("hex" in e for e in data_events(doc)), st
    st, _h, page = browsers["view"].get(base)
    assert st == 200 and 'data-api="/api/history/nodes/fleet:' in page and \
        "As a viewer you see the sessions" in page, page[:300]
    st, _h, page = browsers["op"].get(base)
    assert st == 200 and "on node-c" in page and 'data-content="1"' in page
    # ---- C's token loses History: read (changed in place on C, as its admin's session or
    # Settings form does; no token may): A answers forbidden
    from ser2netweb.web.routes.common import set_token_scopes
    assert rest(c, "PATCH", "/scoped-tokens/00000000000000e1",
                body={"scopes": ["fleet-monitor"]})[0] == 403
    t, _before = c.run(set_token_scopes(c.state, "00000000000000e1", ["fleet-monitor"]))
    assert t.scopes == ("fleet-monitor",)
    node = a.state.config.fleet.nodes[0]
    a.run(a.state.fleet.look(node, fresh=True))
    st, doc = rest(a, "GET", f"{base}/events", TOKENS["operator"])
    assert st == 403 and doc["detail"] == "this node's token for node-c can't read it there"
    st, doc = rest(a, "GET", f"{base}/events", ADMIN)   # (an admin: what to do about it)
    assert st == 403 and "History: read" in doc["detail"], (st, doc)
    c.run(set_token_scopes(c.state, "00000000000000e1", ["fleet-monitor", "history-read"]))
    a.run(a.state.fleet.look(node, fresh=True))
    assert rest(a, "GET", f"{base}/events", TOKENS["operator"])[0] == 200
    print("a remote node: with History: read on its token operators here see the traffic, "
          "viewers here do not (the token could); without that scope (changed in place on "
          "the node) 403  OK")


def test_overview_and_search(n, browsers):
    a = n["a"]
    # each node says when its own line last went to an archive destination (B: two
    # destinations, the newer counts; a watermark moved without a file doesn't)
    sent = {IDS["b"]: 1765000000.5, n["c_key"]: 1765000100.0}
    n["b"].state.archive._marks.update({
        "d-old": {"lines": {K: {"no": 3, "seq": 1, "at": 1764000000.0, "sent": 1764000000.0}}},
        "d-new": {"lines": {K: {"no": 9, "seq": 2, "at": sent[IDS["b"]], "sent": sent[IDS["b"]]},
                            data.BUS_KEY: {"no": 0, "seq": 0, "at": 1766000000.0,
                                           "restarted": True}}}})
    n["c"].state.archive._marks["d-1"] = {
        "lines": {K: {"no": 4, "seq": 1, "at": sent[n["c_key"]], "sent": sent[n["c_key"]]}}}
    try:
        st, doc = rest(a, "GET", "/history/overview", ADMIN)   # (an admin: with the details)
    finally:
        for key in ("d-old", "d-new"):
            n["b"].state.archive._marks.pop(key, None)
        n["c"].state.archive._marks.pop("d-1", None)
    assert st == 200, (st, doc)
    nodes = {x["node"]: x for x in doc["nodes"]}
    assert set(nodes) == {IDS["a"], IDS["b"], IDS["d"], n["c_key"], n["f_key"]}, nodes
    assert nodes[IDS["a"]]["kind"] == "self" and nodes[IDS["a"]]["lines"] == []
    for key in (IDS["b"], n["c_key"]):
        lines = {x["key"]: x for x in nodes[key]["lines"]}
        assert nodes[key]["status"] == "ok" and {K, data.BUS_KEY, GONE} <= set(lines), nodes[key]
        assert lines[GONE]["deleted"] and lines[GONE]["label"] == "Old-PLC"
        assert lines[K]["used"] > 0 and lines[K]["coverage_s"] > 0
        assert lines[K]["archived"] == sent[key], (key, lines[K])
        assert lines[data.BUS_KEY]["archived"] is None and lines[GONE]["archived"] is None
    assert nodes[IDS["d"]]["status"] == "old" and nodes[n["f_key"]]["status"] == "old"
    assert nodes[IDS["d"]]["detail"] == "history needs 3.6 on old-d"
    st, doc = rest(a, "GET", "/history/overview?nodes=local", TOKENS["reader"])
    assert st == 200 and [x["node"] for x in doc["nodes"]] == [IDS["a"]], doc
    # ---- the search across nodes (metadata only)
    st, doc = rest(a, "GET", "/history/search?address=10.0.0.5", TOKENS["viewer"])
    assert st == 200, (st, doc)
    found = {(r["node"], r["key"], r["sid"]) for r in doc["sessions"]}
    assert {(IDS["b"], K, 1), (n["c_key"], K, 1), (IDS["b"], GONE, 1)} <= found, found
    assert all("hex" not in r for r in doc["sessions"])
    assert {x["node"]: x["status"] for x in doc["nodes"]}[IDS["d"]] == "old"
    st, doc = rest(a, "GET", "/history/search?kind=native", TOKENS["viewer"])
    assert {(r["node"], r["key"]) for r in doc["sessions"]} == {
        (IDS["b"], data.BUS_KEY), (n["c_key"], data.BUS_KEY)}, doc["sessions"]
    st, doc = rest(a, "GET", "/history/search?user=ALI&limit=1", TOKENS["viewer"])
    assert len(doc["sessions"]) == 1 and doc["truncated"], doc
    st, doc = rest(a, "GET", f"/history/search?address=10.0.0.5&nodes={IDS['b']}",
                   TOKENS["viewer"])
    assert {r["node"] for r in doc["sessions"]} == {IDS["b"]}, doc
    st, doc = rest(a, "GET", "/history/search?limit=0", TOKENS["viewer"])
    assert st == 400, (st, doc)
    st, doc = ui(browsers["view"], "/api/history/search?address=10.0.0.6")
    assert st == 200 and doc["sessions"] and all(r["peer"] == "10.0.0.6:40000"
                                                 for r in doc["sessions"]), doc
    st, _h, page = browsers["view"].get("/history")
    assert st == 200 and "data-history-overview" in page and "history_overview.js" in page
    print("the overview: every node with its state and lines (deleted marked, the last "
          "archive field), nodes before 3.6.0 as old, ?nodes=local; the session search "
          "across nodes by address, kind, user, nodes and limit  OK")


@contextlib.contextmanager
def _held_exports():
    """Every node's download sends a first piece, then waits until the event it yields is
    set (a slow, filtered download)."""
    from ser2netweb.history import export as hx
    real, go = hx.iter_export, threading.Event()

    def fake(reader, fmt, *args, **kwargs):
        def gen():
            yield b"FIRST\n"
            go.wait(60)
            yield b"LAST\n"
        return gen()
    hx.iter_export = fake
    try:
        yield go
    finally:
        go.set()
        hx.iter_export = real


def _open(node, path, token):
    """A download started (its answer's status read, the body left): (status, the
    connection, the response)."""
    conn = http.client.HTTPConnection("127.0.0.1", node.port, timeout=60)
    conn.request("GET", "/api/v1" + path, headers={"Authorization": f"Bearer {token}"})
    resp = conn.getresponse()
    return resp.status, conn, resp


def _wait_relays(a, want, timeout=10.0):
    from ser2netweb.web.routes import history_nodes as hn
    end = time.monotonic() + timeout
    while hn.relays(a.state).get("", 0) != want and time.monotonic() < end:
        time.sleep(0.05)
    return hn.relays(a.state)


def test_relay_admission(n):
    """Relayed downloads are counted when admitted, before anything is awaited: of 16 that
    arrive at once from 4 callers exactly RELAY_MAX (8) run, each caller at most
    RELAY_PER_CALLER (3); one caller's 4th is refused while another's goes through; every
    place comes back when the downloads end."""

    a = n["a"]
    base = f"/history/nodes/{IDS['b']}/{K}/export"
    callers = [(TOKENS["operator"], "csv"), (TOKENS["reader"], "csv"), (ADMIN, "csv"),
               (TOKENS["viewer"], "sessions-csv")]
    from ser2netweb.web.routes import history as hroutes
    from concurrent.futures import ThreadPoolExecutor
    owner = hroutes.calls_of(n["b"].state).work
    kept_limits, kept_pool = dict(owner.limits), owner.pools["download"]
    # (B's own limits and threads: not what is tested here - also the places of a viewer's
    # session lists, "list": one at a time, B would answer a 2nd one A admitted with 429)
    owner.limits["download"] = (16, 32)
    owner.limits["list"] = (16, 32)
    owner.pools["download"] = ThreadPoolExecutor(20, thread_name_prefix="test-download")
    try:
        _admission(a, base, callers)
        # (the owning node gave every download's place back: passed on framed, ended)
        end = time.monotonic() + 10
        while (owner.held("download") or owner.held("list")) and time.monotonic() < end:
            time.sleep(0.05)
        assert owner.held("download") == owner.held("list") == 0, \
            (owner.held("download"), owner.held("list"))
    finally:
        owner.limits.update(kept_limits)
        owner.pools["download"].shutdown(wait=False)
        owner.pools["download"] = kept_pool
    print("relayed downloads: counted when admitted (16 at once from 4 callers: exactly 8 "
          "run, at most 3 per caller, 8 refused with 429); a caller's 4th refused while "
          "another's runs; every place given back  OK")


def _admission(a, base, callers):
    from ser2netweb.web.routes import history_nodes as hn

    with _held_exports() as go:
        results, lock = [], threading.Lock()

        def one(token, fmt):
            got = _open(a, f"{base}?format={fmt}", token)
            with lock:
                results.append((token, *got))
        threads = [threading.Thread(target=one, args=c) for c in callers for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        ok = [r for r in results if r[1] == 200]
        busy = [r for r in results if r[1] == 429]
        assert len(results) == 16 and len(ok) == hn.RELAY_MAX and len(busy) == 8, \
            [r[1] for r in results]
        for token, _fmt in callers:
            assert sum(1 for r in ok if r[0] == token) <= hn.RELAY_PER_CALLER, token
        got = _wait_relays(a, hn.RELAY_MAX)
        assert got.get("", 0) == hn.RELAY_MAX, (got, [ln for ln in a.lines if "broke off" in ln][-5:])
        for r in busy:
            r[2].close()
        go.set()
        for r in ok:
            body = r[3].read()
            assert body == b"FIRST\nLAST\n", body
            r[2].close()
        assert _wait_relays(a, 0) == {}, hn.relays(a.state)
        # ---- one caller's 4th is refused, another caller's is not
        go.clear()
        mine = [_open(a, f"{base}?format=csv", TOKENS["operator"]) for _ in range(3)]
        assert [m[0] for m in mine] == [200] * 3
        st, conn4, resp4 = _open(a, f"{base}?format=csv", TOKENS["operator"])
        detail = json.loads(resp4.read())["detail"]
        assert st == 429 and "of yours" in detail, (st, detail)
        conn4.close()
        other = _open(a, f"{base}?format=csv", TOKENS["reader"])
        assert other[0] == 200
        go.set()
        for m in [*mine, other]:
            m[2].read()
            m[1].close()
        assert _wait_relays(a, 0) == {}, hn.relays(a.state)


def test_remote_search_and_errors(n):
    """A remote node's search: whether it read every line comes through (its places per
    claimed user: test_token_places). A remote node's errors reach admins only; the claimed
    user is plain text and recorded only for History: read tokens; the header of a long
    name is cut, not dropped; a remote answer too large is a 413."""
    from ser2netweb.web.routes import history as hroutes
    from ser2netweb.web.routes import history_nodes as hn

    a, c = n["a"], n["c"]
    # ---- the remote's complete: false comes through (its own search stops at its budget)
    kept = hn.SEARCH_BUDGET_S
    try:
        hn.SEARCH_BUDGET_S = 0.0
        st, doc = rest(a, "GET", f"/history/search?nodes={n['c_key']}", ADMIN)
        assert st == 200 and doc["complete"] is False and \
            doc["nodes"][0]["complete"] is False, doc
    finally:
        hn.SEARCH_BUDGET_S = kept
    # (a slow runner may take longer than the default 3 s for the remote's whole search)
    try:
        hn.SEARCH_BUDGET_S = 60.0
        st, doc = rest(a, "GET", f"/history/search?nodes={n['c_key']}", ADMIN)
    finally:
        hn.SEARCH_BUDGET_S = kept
    assert doc["complete"] is True and doc["nodes"][0]["complete"] is True, doc

    # ---- the claimed user: plain text, capped, only for History: read tokens, a claim
    nasty = "node-x/al‮ice ​\x07" + "y" * 400
    for token, recorded in ((C_READER, True), (C_ROLE["operator"], False)):
        req = urllib.request.Request(
            f"{c.url}/api/v1/history/{K}/export?format=sessions-csv",
            headers={"Authorization": f"Bearer {token}",
                     "X-Ser2net-Acting-User": urllib.parse.quote(nasty)})
        with urllib.request.urlopen(req, timeout=30, context=_ctx()) as r:
            assert r.status == 200
        rec = [x for x in c.state.read_audit() if x["action"] == "api_history_export"][0]
        if recorded:
            claim = rec["detail"].split('(claimed by the calling node: "', 1)[1].rstrip('")')
            assert claim.startswith("node-x/alicey") and len(claim) <= hroutes.ACTING_MAX \
                and not any(ch in claim for ch in "‮ ​\x07"), rec
        else:
            assert "claimed" not in rec["detail"], rec
    long_name = types.SimpleNamespace(config=types.SimpleNamespace(
        admin_ui=a.state.config.admin_ui))
    who = hroutes.Who("用" * 150, "operator", "用" * 150, "x", False)
    header = hn.acting_header(long_name, who)[hroutes.ACTING_HEADER]
    assert 0 < len(header) <= hn.ACTING_ENCODED_MAX and "%" not in header[-2:], header[-10:]
    assert urllib.parse.unquote(header).startswith("node-a/用")

    # ---- a remote node's errors: details for admins only
    node = a.state.config.fleet.nodes[0]
    kept_pin = node.tls_sha256
    try:
        node.tls_sha256 = "ab" * 32
        a.run(a.state.fleet.look(node, fresh=True))
        base = f"/history/nodes/{n['c_key']}/{K}"
        for token, admin in ((TOKENS["viewer"], False), (TOKENS["reader"], False),
                             (TOKENS["operator"], False), (ADMIN, True)):
            for path in (f"{base}/sessions", f"{base}/export?format=sessions-csv",
                         f"/history/nodes/{n['c_key']}"):
                st, doc = rest(a, "GET", path, token)
                assert st == 502, (path, st, doc)
                assert ("certificate" in doc["detail"]) == admin, (token, path, doc)
                if not admin:
                    assert doc["detail"] == "node-c does not answer", doc
    finally:
        node.tls_sha256 = kept_pin
        a.run(a.state.fleet.look(node, fresh=True))
    # ---- a remote answer too large for this node: 413, as a cluster node's
    kept_max = hn.REMOTE_REPLY_MAX
    try:
        hn.REMOTE_REPLY_MAX = 200
        st, doc = rest(a, "GET", f"/history/nodes/{n['c_key']}/{K}/events?limit=500",
                       TOKENS["operator"])
        assert st == 413 and doc["error"] == "too_large", (st, doc)
    finally:
        hn.REMOTE_REPLY_MAX = kept_max
    print("a remote node's search says when it did not read every line; "
          "its errors (here a changed certificate) "
          "reach admins only, others a plain text; the claimed user is plain text, capped, "
          "recorded only for History: read tokens and marked as a claim; a long name's "
          "header cut, not dropped; a remote answer too large: 413  OK")


def test_remote_keepalive(n):
    """A remote node's download with a long quiet stretch (longer than the read timeout)
    goes through: the remote frames it with keep-alives, as a cluster node does."""
    from ser2netweb.history import export as hx
    from ser2netweb.updates import fleetnet

    a = n["a"]
    real, kept = hx.iter_export, (fleetnet.STREAM_READ_S, cl.STREAM_KEEPALIVE_S)

    def fake(reader, fmt, *args, **kwargs):
        def gen():
            yield b"PIECE-1\n"
            time.sleep(2.5)
            yield b"PIECE-2\n"
        return gen()
    try:
        hx.iter_export = fake
        fleetnet.STREAM_READ_S, cl.STREAM_KEEPALIVE_S = 1.0, 0.3
        st, body, err = _fetch(a, f"/history/nodes/{n['c_key']}/{K}/export?format=csv",
                               TOKENS["operator"])
        assert st == 200 and body == b"PIECE-1\nPIECE-2\n" and err is None, (st, body, err)
    finally:
        hx.iter_export = real
        fleetnet.STREAM_READ_S, cl.STREAM_KEEPALIVE_S = kept
    from ser2netweb.web.routes import history as hroutes
    work, end = hroutes.calls_of(n["c"].state).work, time.monotonic() + 10
    while work.held("download") and time.monotonic() < end:
        time.sleep(0.05)
    assert work.held("download") == 0, work.held("download")   # (its place given back)
    print("a remote node's download with a quiet stretch longer than the read timeout goes "
          "through (framed, keep-alives)  OK")


def _leave(conn, rst):
    """A client that goes away: abruptly (RST) or with a FIN."""
    sock = conn.sock
    if rst and sock is not None:
        import socket
        import struct
        fmt = "HH" if os.name == "nt" else "ii"
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(fmt, 1, 0))
        with contextlib.suppress(OSError):
            sock.close()
    conn.close()


def _wait_held(work, kind, want, timeout=10.0):
    end = time.monotonic() + timeout
    while work.held(kind) != want and time.monotonic() < end:
        time.sleep(0.05)
    return work.held(kind)


def _clients_leave(a, owner, path):
    """Four downloads of `owner` through A at once; two clients go away half-way (one RST,
    one FIN) while every relay waits for its next piece; the other two must come whole."""
    from ser2netweb.web.routes import history as hroutes
    from ser2netweb.web.routes import history_nodes as hn

    work = hroutes.calls_of(owner.state).work
    tokens = [TOKENS["operator"], TOKENS["reader"], ADMIN]
    with _held_exports() as go:
        opened = [_open(a, path, tokens[i % 3]) for i in range(4)]
        assert [o[0] for o in opened] == [200] * 4, [o[0] for o in opened]
        firsts = [o[2].read1(64) for o in opened]
        assert firsts == [b"FIRST\n"] * 4, firsts
        assert _wait_held(work, "download", 4) == 4
        time.sleep(0.3)   # (every relay's next read under way on A)
        _leave(opened[2][1], rst=True)
        _leave(opened[3][1], rst=False)
        assert _wait_relays(a, 2).get("", 0) == 2, hn.relays(a.state)
        # (and their downloads ended on the owning node at once - the connection closed, its
        # handling cancelled there: their places back while its making still waits)
        assert _wait_held(work, "download", 2) == 2, work.held("download")
        time.sleep(0.3)
        go.set()
        for (_st, conn, resp), first in zip(opened[:2], firsts[:2]):
            try:
                body, err = first + resp.read(), None
            except (OSError, http.client.HTTPException) as e:
                body, err = first, type(e).__name__
            conn.close()
            assert body == b"FIRST\nLAST\n" and err is None, (body, err)
    assert _wait_relays(a, 0) == {}, hn.relays(a.state)
    assert _wait_held(work, "download", 0) == 0, work.held("download")
    # ---- and the downloads after it come whole (no read thread left broken)
    for _ in range(3):
        st, body, err = _fetch(a, path, TOKENS["operator"])
        assert st == 200 and body and err is None, (st, body[:80], err)


def test_tls_relays(n):
    """Downloads of other nodes - a cluster node over HTTP and with Admin TLS, a remote node -
    while some of their clients go away half-way: those end on the owning node at once (the
    handling cancelled here and there), the others' come whole, and so do the downloads
    after (a client gone ends its read with the read side shut down, on a thread of its own:
    no TLS error is left behind for another download to get)."""
    from concurrent.futures import ThreadPoolExecutor

    from ser2netweb.web.routes import history as hroutes

    a = n["a"]
    e = Node("node-e", free_port(), iid="e5e5e5e5e5e5e5e5", tls=n["c_cert"], fill=True,
             more={"cluster": {"enabled": True, "key": KEY, "discovery": False},
                   **line_configs()})
    peer = f"https://127.0.0.1:{e.port}"
    a.state.config.cluster.peers.append(peer)
    try:
        for owner, node_id in ((n["b"], IDS["b"]), (e, "e5e5e5e5e5e5e5e5"),
                               (n["c"], n["c_key"])):
            work = hroutes.calls_of(owner.state).work
            kept = dict(work.limits), work.pools["download"]
            # (the owning node's own limits and threads: not what is tested here)
            work.limits["download"] = (16, 32)
            work.pools["download"] = ThreadPoolExecutor(20, thread_name_prefix="test-tls")
            try:
                for _ in range(3):
                    _clients_leave(a, owner, f"/history/nodes/{node_id}/{K}/export?format=csv")
            finally:
                work.limits.update(kept[0])
                work.pools["download"].shutdown(wait=False)
                work.pools["download"] = kept[1]
    finally:
        a.state.config.cluster.peers.remove(peer)
        e.close()
    broke = [ln for ln in a.lines if "broke off" in ln and "node-" in ln and "Broken pipe" in ln]
    assert not broke, broke[-3:]
    print("downloads of a cluster node (HTTP, TLS) and a remote node: two of four clients "
          "gone half-way (RST, FIN) end there at once, the other two whole, and the "
          "downloads after it too  OK")


def test_slow_client_through(n):
    """A client that takes a download through this node slower than SLOW_RATE for
    SLOW_WINDOW_S is broken off, as one of this node's own downloads is: it holds neither
    this node's relay place nor the owning node's download place for long."""
    from ser2netweb.history import export as hx
    from ser2netweb.web.routes import history as hroutes
    from ser2netweb.web.routes import history_nodes as hn

    a = n["a"]
    real, kept = hx.iter_export, (hroutes.SLOW_RATE, hroutes.SLOW_WINDOW_S)

    def fake(reader, fmt, *args, **kwargs):
        def gen():
            for _ in range(400):   # (more than the sockets' buffers take)
                yield b"x" * 65536
        return gen()
    try:
        hx.iter_export = fake
        hroutes.SLOW_RATE, hroutes.SLOW_WINDOW_S = 10 ** 9, 1.0
        for owner, node_id in ((n["b"], IDS["b"]), (n["c"], n["c_key"])):
            work = hroutes.calls_of(owner.state).work
            st, conn, resp = _open(a, f"/history/nodes/{node_id}/{K}/export?format=csv",
                                   TOKENS["operator"])
            assert st == 200 and resp.read1(1) == b"x"   # (then nothing taken)
            assert _wait_relays(a, 0, timeout=20) == {}, hn.relays(a.state)
            assert _wait_held(work, "download", 0, timeout=20) == 0, work.held("download")
            conn.close()
    finally:
        hx.iter_export = real
        hroutes.SLOW_RATE, hroutes.SLOW_WINDOW_S = kept
    print("a client too slow for a download through this node is broken off: neither this "
          "node's relay place nor the owning node's download place stays held  OK")


def test_search_busy_nodes(n):
    """A node whose session search did not run - busy (no read place there), or no answer
    in time - reads as busy or failed and the search as incomplete; never as "ok, 0
    sessions, complete"."""
    from ser2netweb.updates.fleetnet import NodeError
    from ser2netweb.web.routes import history as hroutes

    a, b, c = n["a"], n["b"], n["c"]
    both = f"{n['c_key']},{IDS['b']}"
    works = [hroutes.calls_of(x.state).work for x in (b, c)]
    kept = [w.limits["read"] for w in works]
    results = {}
    try:
        for w in works:
            w.limits["read"] = (2, 0)   # (no read place there for anybody)

        def run(name, node, path, token):
            results[name] = rest(node, "GET", path, token)
        jobs = [threading.Thread(target=run, args=args) for args in (
            ("viewer", a, f"/history/search?nodes={both}", TOKENS["viewer"]),
            ("admin", a, f"/history/search?nodes={both}", ADMIN),
            ("c-itself", c, "/history/search?nodes=local", C_READER))]
        for t in jobs:
            t.start()
        for t in jobs:
            t.join(60)
    finally:
        for w, k in zip(works, kept):
            w.limits["read"] = k
    for name in ("viewer", "admin"):
        st, doc = results[name]
        assert st == 200 and doc["complete"] is False and doc["sessions"] == [], (name, doc)
        assert {v["node"] for v in doc["nodes"]} == {n["c_key"], IDS["b"]}, doc
        for v in doc["nodes"]:
            assert v["status"] == "busy" and v["complete"] is False and "count" not in v, \
                (name, v)
            assert bool(v["detail"]) == (name == "admin"), (name, v)
    st, doc = results["c-itself"]   # (what A reads: its own node's entry)
    assert st == 200 and doc["complete"] is False and doc["nodes"][0]["status"] == "busy" \
        and doc["nodes"][0]["complete"] is False, doc
    # ---- a remote node that does not answer in time
    fleet, real = a.state.fleet, a.state.fleet.get

    async def late(*args, **kwargs):
        raise NodeError("unreachable", "no whole answer within 20 s")
    fleet.get = late
    try:
        st, doc = rest(a, "GET", f"/history/search?nodes={n['c_key']}", TOKENS["operator"])
    finally:
        fleet.get = real
    assert st == 200 and doc["complete"] is False, doc
    assert doc["nodes"][0]["status"] == "error" and doc["nodes"][0]["complete"] is False \
        and doc["nodes"][0]["detail"] == "", doc
    st, doc = rest(a, "GET", f"/history/search?nodes={both}", TOKENS["operator"])
    assert st == 200 and doc["complete"] is True and all(
        v["status"] == "ok" and v["complete"] for v in doc["nodes"]), doc
    print("a node whose search did not run (busy there: cluster and remote; no answer in "
          "time) reads as busy or failed, the search as incomplete - never as ok, 0 "
          "sessions, complete  OK")


def test_token_places(n):
    """All calls of one History: read token - claimed for another node's users or not -
    have at most TOKEN_USERS times one user's places, and under half of everybody's; the
    download place kept for operators and admins stays theirs: such a token (or two users of
    the node that reads with it) never takes a node's download places from its own admin."""
    from starlette.requests import Request

    from ser2netweb.web.routes import history as hroutes

    def request(claim):
        headers = [(b"x-ser2net-acting-user", urllib.parse.quote(claim).encode())] \
            if claim else []
        return Request({"type": "http", "method": "GET", "path": "/", "headers": headers,
                        "query_string": b""})
    collector = hroutes.Who("api-token:for-a", "viewer", "api-token:for-a", "x", True,
                            "fleet-monitor", ("fleet-monitor", "history-read"))
    plain = hroutes.Who("api-token:viewer", "viewer", "api-token:viewer", "x", True)
    root = hroutes.Who("root", "admin", "root", "x", False)
    op = hroutes.Who("api-token:op", "operator", "api-token:op", "x", True)
    scoped_admin = hroutes.Who("api-token:adm", "admin", "api-token:adm", "x", True, "",
                               ("history-read",))
    assert hroutes.acting(request("node-a/ali"), plain) == ("api-token:viewer", "", False)
    assert hroutes.acting(request("node-a/ali"), collector) == (
        "api-token:for-a|node-a/ali", "api-token:for-a", False)
    assert hroutes.acting(request(""), collector) == (   # (not claimed: the token's too)
        "api-token:for-a", "api-token:for-a", False)
    assert hroutes.acting(request(""), root).privileged
    assert hroutes.acting(request(""), op).privileged
    assert not hroutes.acting(request(""), scoped_admin).privileged
    work = hroutes.Work()
    try:
        for kind in ("read", "download"):
            per_user, everybody = work.limits[kind]
            share = min(per_user * hroutes.TOKEN_USERS, everybody // 2)
            reserved = hroutes.DOWNLOADS_RESERVED if kind == "download" else 0

            async def places(kind=kind, per_user=per_user, everybody=everybody):
                got = []
                for claim in ("", "node-a/ali", "node-a/veli", "node-a/ayse", ""):
                    place = hroutes.acting(request(claim), collector)
                    for _ in range(per_user):
                        got.append(await work.enter(kind, *place, wait_s=0.05))
                others = []   # (then other users, one place each, as long as there is one)
                for i in range(everybody):
                    others.append(await work.enter(kind, f"user-{i}", wait_s=0.05))
                last = await work.enter(kind, *hroutes.acting(request(""), root), wait_s=0.05)
                return got, others, last
            got, others, last = asyncio.run(places())
            assert got.count(True) == share and got[:share] == [True] * share, (kind, got)
            assert others.count(True) == everybody - reserved - share, (kind, others)
            assert last == bool(reserved), f"{kind}: the place kept for operators: {last}"
            assert work.held(kind) == everybody
    finally:
        work.close()

    # ---- on a node: one History: read token, plain and claimed, two downloads in all; an
    # operator one more; the node's own admin the place kept for them, at once
    c = n["c"]
    cw = hroutes.calls_of(c.state).work

    def start(token, claim=""):
        headers = {"Authorization": f"Bearer {token}"}
        if claim:
            headers["X-Ser2net-Acting-User"] = urllib.parse.quote(claim)
        conn = http.client.HTTPSConnection("127.0.0.1", c.port, timeout=30, context=_ctx())
        t0 = time.monotonic()
        conn.request("GET", f"/api/v1/history/{K}/export?format=csv", headers=headers)
        resp = conn.getresponse()
        return resp.status, conn, resp, time.monotonic() - t0
    with _held_exports() as go:
        held = [start(C_READER), start(C_READER, "node-a/u1")]
        assert [h[0] for h in held] == [200, 200], [h[0] for h in held]
        held.append(start(C_ROLE["operator"]))
        assert held[-1][0] == 200
        refused = {}

        def try_one(name, token, claim=""):
            got = start(token, claim)
            refused[name] = got[0]
            got[1].close()
        jobs = [threading.Thread(target=try_one, args=a) for a in (
            ("claimed", C_READER, "node-a/u2"), ("plain", C_READER, ""))]
        for t in jobs:
            t.start()
        for t in jobs:
            t.join(30)
        assert refused == {"claimed": 429, "plain": 429}, refused
        mine = start(ADMIN)
        assert mine[0] == 200 and mine[3] < 2.0, mine[::3]   # (at once: the place kept)
        held.append(mine)
        assert cw.held("download") == hroutes.ALL_DOWNLOADS
        go.set()
        for h in held:
            assert h[2].read() == b"FIRST\nLAST\n"
            h[1].close()
    assert _wait_held(cw, "download", 0) == 0
    print("one History: read token's calls, claimed or not: at most twice one user's "
          "places and under half of everybody's; the download place kept for operators and "
          "admins stays theirs - the node's own admin downloads while the token holds what "
          "it may  OK")


def test_head_through(n):
    """A HEAD of a download through this node is a HEAD on the owning node (cluster and
    remote): the download's headers, nothing made, and not audited here or there (as a
    HEAD of this node's own download)."""
    from ser2netweb.history import export as hx
    from ser2netweb.web.routes import history as hroutes

    a = n["a"]
    made, real = [], hx.iter_export

    def fake(reader, fmt, *args, **kwargs):
        def gen():
            made.append(fmt)
            yield b"MADE\n"
        return gen()

    def exports(node):
        return sum(1 for x in node.state.read_audit() if x["action"].endswith("history_export"))
    for owner, node_id in ((n["b"], IDS["b"]), (n["c"], n["c_key"])):
        path = f"/api/v1/history/nodes/{node_id}/{K}/export?format=csv"
        before = (exports(a), exports(owner))
        hx.iter_export = fake
        try:
            conn = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
            conn.request("HEAD", path, headers={"Authorization": f"Bearer {ADMIN}"})
            resp = conn.getresponse()
            body = resp.read()
            heads = {k.lower(): v for k, v in resp.getheaders()}
            conn.close()
        finally:
            hx.iter_export = real
        assert resp.status == 200 and body == b"", (resp.status, body)
        assert heads["content-type"].startswith("text/csv"), heads
        assert heads["content-disposition"].startswith("attachment;") and ".csv" in \
            heads["content-disposition"], heads
        assert made == [], made   # (nothing made there)
        assert (exports(a), exports(owner)) == before, ((exports(a), exports(owner)), before)
        assert _wait_held(hroutes.calls_of(owner.state).work, "read", 0) == 0
        # ---- the owning node refuses it: its answer's status
        conn = http.client.HTTPConnection("127.0.0.1", a.port, timeout=30)
        conn.request("HEAD", path.replace("format=csv", "format=nope"),
                     headers={"Authorization": f"Bearer {ADMIN}"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 400, resp.status
    print("a HEAD of a download through this node: a HEAD on the owning node (cluster, "
          "remote), its headers, nothing made, not audited  OK")


def test_history_gate(n):
    """Remote nodes' history is read through a gate and threads of its own: with every
    place of Fleet updates' gate taken, a remote line still reads; with every history place
    taken, Fleet updates still looks at its nodes (and a history read waits)."""
    from ser2netweb.updates import fleet as fleet_mod

    a = n["a"]
    fleet = a.state.fleet
    node = next(x for x in a.state.config.fleet.nodes if x.url == n["c"].url)

    async def take(sem, count):
        for _ in range(count):
            await sem.acquire()

    async def give(sem, count):
        for _ in range(count):
            sem.release()
    page = fleet._limit()
    a.run(take(page, fleet_mod.PARALLEL))
    try:
        t0 = time.monotonic()
        st, doc = rest(a, "GET", f"/history/nodes/{n['c_key']}/{K}/sessions",
                       TOKENS["operator"])
        assert st == 200 and time.monotonic() - t0 < 5, (st, doc)
    finally:
        a.run(give(page, fleet_mod.PARALLEL))
    assert fleet._history_gate is not None
    a.run(take(fleet._history_gate, fleet_mod.HISTORY_PARALLEL))
    try:
        seen = a.run(fleet.look(node, fresh=True))
        assert seen["status"] == "ok", seen

        async def waits():
            try:
                await asyncio.wait_for(fleet.get(node, "/api/v1/info"), 0.5)
            except asyncio.TimeoutError:
                return True
            return False
        assert a.run(waits()), "a history read did not wait for its own gate"
    finally:
        a.run(give(fleet._history_gate, fleet_mod.HISTORY_PARALLEL))
    print("remote history reads: a gate and threads of their own, apart from Fleet "
          "updates'  OK")


def test_relay_counts_locked(n):
    """The places of relayed downloads change only under their lock (a download is given
    back from the event loop or from Starlette's threads)."""
    from ser2netweb.web.routes import history as hroutes
    from ser2netweb.web.routes import history_nodes as hn

    a = n["a"]
    who = hroutes.Who("lock-test", "operator", "lock-test", "x", True)
    slot = hn._admit(a.state, who)
    assert slot is not None and hn.relays(a.state).get("lock-test") == 1
    got = []
    with hn._RELAY_LOCK:
        release = threading.Thread(target=slot.release)
        admit = threading.Thread(target=lambda: got.append(hn._admit(a.state, who)))
        release.start()
        admit.start()
        release.join(0.3)
        admit.join(0.3)
        assert release.is_alive() and admit.is_alive(), "counted without the lock"
    release.join(5)
    admit.join(5)
    got[0].release()
    assert "lock-test" not in hn.relays(a.state), hn.relays(a.state)

    def churn():
        for _ in range(300):
            s = hn._admit(a.state, who)
            if s is not None:
                s.release()
                s.release()   # (once only)
    threads = [threading.Thread(target=churn) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert hn.relays(a.state) == {}, hn.relays(a.state)
    print("relayed downloads' places: changed under their lock only  OK")


def test_open_access(n):
    """An open-access visitor (no login) sees this node's history only."""
    a = n["a"]
    a.state.config.admin_ui.require_login = False
    try:
        visitor = Browser(a.url)
        st, doc = ui(visitor, "/api/history/overview")
        assert st == 200 and [x["node"] for x in doc["nodes"]] == [IDS["a"]], (st, doc)
        st, doc = ui(visitor, f"/api/history/nodes/{IDS['b']}/{K}/events")
        assert st == 404, (st, doc)
        st, doc = ui(visitor, "/api/history/search?address=10.0.0.5")
        assert st == 200 and doc["sessions"] == [] and len(doc["nodes"]) == 1, (st, doc)
    finally:
        a.state.config.admin_ui.require_login = True
    print("open access: this node's history only  OK")


def _fetch(node, path, token):
    """A download as its client sees it: (status, the bytes received, how it ended: None
    when it came whole, else the error - an incomplete answer, a broken connection)."""
    conn = http.client.HTTPConnection("127.0.0.1", node.port, timeout=30)
    conn.request("GET", "/api/v1" + path, headers={"Authorization": f"Bearer {token}"})
    resp = conn.getresponse()
    try:
        body, err = resp.read(), None
    except http.client.IncompleteRead as e:
        body, err = e.partial, "IncompleteRead"
    except (OSError, http.client.HTTPException) as e:
        body, err = b"", type(e).__name__
    conn.close()
    return resp.status, body, err


@contextlib.contextmanager
def _export_pieces(fail=False):
    """Every node's JSON Lines download is three pieces (PIECE-1..3) - or fails after the
    first (the owning node's disk went away)."""
    from ser2netweb.history import export as hx
    real = hx.iter_export

    def fake(reader, fmt, *args, **kwargs):
        if fmt != "jsonl":
            return real(reader, fmt, *args, **kwargs)

        def gen():
            yield b"PIECE-1\n"
            if fail:
                raise OSError("the disk went away")
            yield b"PIECE-2\n"
            yield b"PIECE-3\n"
        return gen()
    hx.iter_export = fake
    try:
        yield
    finally:
        hx.iter_export = real


@contextlib.contextmanager
def _owner_frames(change):
    """The owning node's signed stream with change(frames) applied after it signed them:
    what a man in the middle of a plain-HTTP cluster link can do."""
    from ser2netweb.web.routes import history_nodes as hn
    real = hn._framed

    async def framed(resp, signer):
        out = [f async for f in real(resp, signer)]
        for f in change(out):
            yield f
    hn._framed = framed
    try:
        yield
    finally:
        hn._framed = real


def _flip_second_data(frames):
    out, seen = [], 0
    for f in frames:
        if f[:1] == cl.FRAME_DATA:
            seen += 1
            if seen == 2:
                f = f[:6] + bytes([f[6] ^ 0x01]) + f[7:]
        out.append(f)
    return out


def test_broken_downloads(n):
    """A download through this node that breaks - a frame of the owning node altered on the
    way, the answer cut off before its end, the owning node failing half-way (cluster and
    remote) - never passes on altered bytes, and its client sees an incomplete download,
    never a complete one."""
    a = n["a"]
    tok = TOKENS["operator"]
    path_b = f"/history/nodes/{IDS['b']}/{K}/export?format=jsonl"
    path_c = f"/history/nodes/{n['c_key']}/{K}/export?format=jsonl"
    with _export_pieces():
        for path in (path_b, path_c):
            st, body, err = _fetch(a, path, tok)
            assert st == 200 and body == b"PIECE-1\nPIECE-2\nPIECE-3\n" and err is None, \
                (path, st, body, err)
        with _owner_frames(_flip_second_data):
            st, body, err = _fetch(a, path_b, tok)
            assert st == 200 and b"PIECE-1" in body and b"PIECE-2" not in body and \
                b"PIECE-3" not in body, body          # (the altered frame never passed on)
            assert err, "an altered download ended as complete"
        with _owner_frames(lambda frames: frames[:-1]):      # (no end frame: cut off)
            st, body, err = _fetch(a, path_b, tok)
            assert st == 200 and err, "a cut-off download ended as complete"
    with _export_pieces(fail=True):
        for path in (path_b, path_c):
            st, body, err = _fetch(a, path, tok)
            assert st == 200 and b"PIECE-1" in body and b"PIECE-2" not in body, (path, body)
            assert err, f"{path}: a failed download ended as complete"
    assert any("history download from node-b broke off" in ln and "not signed" in ln
               for ln in a.lines), "the altered frame was not noticed"
    print("broken downloads through this node: an altered frame is never passed on; the "
          "client sees every broken download (altered, cut off, the owning node failing: "
          "cluster and remote) as incomplete, never as complete  OK")


def test_token_rules(n):
    """A remote node's history is read only with the scope History: read on its token: a
    token without scopes (3.5's pasted viewer, operator or admin token) reads none of it;
    the inventory (addresses, versions, errors) is for admins only."""
    a = n["a"]
    node = a.state.config.fleet.nodes[0]
    base = f"/history/nodes/{n['c_key']}/{K}"
    kept = node.token
    try:
        for which, token in (("viewer", C_ROLE["viewer"]), ("operator", C_ROLE["operator"]),
                             ("admin", ADMIN)):
            node.token = token
            seen = a.run(a.state.fleet.look(node, fresh=True))
            assert seen["status"] == "ok" and seen["token"]["history"] is False, \
                (which, seen["token"])
            for tok in (TOKENS["viewer"], TOKENS["operator"], TOKENS["reader"], ADMIN):
                st, doc = rest(a, "GET", f"{base}/sessions", tok)
                assert st == 403 and ("re-enrol" in doc["detail"]) == (tok == ADMIN), \
                    (which, tok, st, doc)   # (what to do about it: for admins)
                st, _d = rest(a, "GET", f"{base}/export?format=sessions-csv", tok)
                assert st == 403, (which, st)
            st, doc = rest(a, "GET", "/history/overview", ADMIN)
            row = next(x for x in doc["nodes"] if x["node"] == n["c_key"])
            assert row["status"] == "forbidden" and row["lines"] == [], row
    finally:
        node.token = kept
        a.run(a.state.fleet.look(node, fresh=True))
    assert rest(a, "GET", f"{base}/sessions", TOKENS["operator"])[0] == 200
    # ---- the inventory: admins only (as GET /api/v1/fleet/nodes)
    for tok in (TOKENS["viewer"], TOKENS["operator"], TOKENS["reader"]):
        st, doc = rest(a, "GET", "/history/overview", tok)
        assert st == 200, (st, doc)
        for x in doc["nodes"]:
            if x["kind"] != "self":
                assert x["addr"] == x["url"] == x["version"] == x["detail"] == "", x
        st, doc = rest(a, "GET", "/history/search?address=10.0.0.5", tok)
        assert all(x["url"] == x["addr"] == "" for x in doc["nodes"] if x["kind"] != "self")
    st, doc = rest(a, "GET", "/history/overview", ADMIN)
    rows = {x["node"]: x for x in doc["nodes"]}
    assert rows[n["c_key"]]["url"] == n["c"].url and rows[n["c_key"]]["version"], rows
    assert rows[n["f_key"]]["detail"] == "history needs 3.6 on old-f", rows
    st, _h, page = n["browsers"]["op"].get(f"/history/nodes/{n['c_key']}/{K}")
    assert st == 200 and n["c"].url not in page, "an operator saw the node's address"
    st, _h, page = n["browsers"]["admin"].get(f"/history/nodes/{n['c_key']}/{K}")
    assert st == 200 and n["c"].url in page
    print("a remote node's history only with History: read on its token (3.5's viewer, "
          "operator and admin tokens: 403, \"re-enrol\"); the other nodes' addresses, "
          "versions and errors for admins only  OK")


def test_limits_and_nits(n):
    """The relays and searches are bounded; a cluster node's answer too large for the asker
    is refused there; the claimed user is in the remote node's audit log; viewers' events
    are an allow list; peer user names lose control characters."""
    from ser2netweb.engine.cluster import PeerAuth
    from ser2netweb.web.routes import cluster as cluster_routes
    from ser2netweb.web.routes import history as hroutes
    from ser2netweb.web.routes import history_nodes as hn

    a, b, c = n["a"], n["b"], n["c"]
    tok = TOKENS["operator"]
    # ---- the remote node names who read, as this node says (its audit log)
    st, _body, _h = rest(a, "GET", f"/history/nodes/{n['c_key']}/{K}/export?format=csv", tok,
                         raw=True)
    assert st == 200
    rec = [r for r in c.state.read_audit() if r["action"] == "api_history_export"]
    assert rec and rec[0]["user"] == "api-token:for-a" and \
        '(claimed by the calling node: "node-a/api-token:operator")' in rec[0]["detail"], \
        rec[:1]
    # ---- RELAY_MAX downloads at a time; a search reads SEARCH_BUDGET_S at most
    kept = hn.RELAY_MAX, hn.SEARCH_BUDGET_S, hn.PEER_REPLY_MAX
    try:
        hn.RELAY_MAX = 0
        st, doc = rest(a, "GET", f"/history/nodes/{IDS['b']}/{K}/export?format=csv", tok)
        assert st == 429 and doc["error"] == "busy", (st, doc)
        hn.RELAY_MAX = kept[0]
        hn.SEARCH_BUDGET_S = 0.0
        st, doc = rest(b, "GET", "/history/search?nodes=local", ADMIN)
        assert st == 200 and doc["truncated"] and doc["nodes"][0]["complete"] is False, doc
        hn.SEARCH_BUDGET_S = kept[1]
        hn.PEER_REPLY_MAX = 200
        st, doc = rest(a, "GET", f"/history/nodes/{IDS['b']}/{K}/events?limit=500", tok)
        assert st == 413 and doc["error"] == "too_large", (st, doc)
    finally:
        hn.RELAY_MAX, hn.SEARCH_BUDGET_S, hn.PEER_REPLY_MAX = kept
    assert rest(a, "GET", f"/history/nodes/{IDS['b']}/{K}/events?limit=5", tok)[0] == 200
    # ---- a viewer's events: only what this node's own lines give one (no meta)
    viewer = hroutes.Who("v", "viewer", "v", "127.0.0.1", True)
    got = hn.strip_content("events", {"events": [
        {"no": 1, "ts": 2, "type": "to_device", "sid": 3, "dir": "to", "len": 4, "hex": "aa",
         "text": "x", "secret_from_a_later_release": 1, "meta": {"unit": 1}}]}, viewer)
    assert got["events"] == [{"no": 1, "ts": 2, "type": "to_device", "sid": 3, "dir": "to",
                              "len": 4}] and got["content"] is False, got
    # ---- a peer's user name and node name without control characters (audit lines)
    who = cluster_routes._peer_actor(PeerAuth(ok=True, sender="x"),
                                     {"_actor": "al\r\ni\x1b", "_actor_node": "no\x00de\n"})
    assert who == "cluster-peer:node/ali", who
    print("bounded: RELAY_MAX downloads (429), a search's time budget (complete: false), a "
          "cluster answer too large refused on its node (413); the remote node audits who "
          "read as this node's claim; viewers' events an allow list; no control characters "
          "in a peer's user name  OK")


def test_long_check(n):
    """The chain check of another node's line that takes longer than an answer is waited for
    there: its result still comes, with keep-alives until then, from one check."""
    from ser2netweb.engine import cluster as cl
    from ser2netweb.web.routes import history_nodes as hn

    a, runs, keeps = n["a"], [], []
    real_frame = cl.StreamSigner.frame

    def frame(self, kind, *args):
        if kind == cl.FRAME_KEEP:
            keeps.append(kind)
        return real_frame(self, kind, *args)

    def slow(history):
        real = history.verify

        async def verify(*args, **kw):
            runs.append(args[0])
            await asyncio.sleep(3.0)
            return await real(*args, **kw)
        return verify
    kept = hn.PEER_TIMEOUT_S, cl.STREAM_KEEPALIVE_S
    hn.PEER_TIMEOUT_S, cl.STREAM_KEEPALIVE_S = 1.0, 0.3
    cl.StreamSigner.frame = frame
    try:
        for node, key in ((n["b"], IDS["b"]), (n["c"], n["c_key"])):
            del runs[:], keeps[:]
            node.state.history.verify = slow(node.state.history)
            # (a result of the last few seconds would be given again: not of this line)
            calls = hroutes_of(node.state)
            calls._verified.clear()
            try:
                st, doc = rest(a, "GET", f"/history/nodes/{key}/{K}/verify", TOKENS["operator"])
            finally:
                del node.state.history.verify
            assert st == 200 and doc["status"] == "verified", (key, st, doc)
            assert runs == [K] and keeps, (key, runs, len(keeps))
    finally:
        hn.PEER_TIMEOUT_S, cl.STREAM_KEEPALIVE_S = kept
        cl.StreamSigner.frame = real_frame
    print("a chain check of a cluster and a remote node's line that takes longer than an "
          "answer is waited for: its result, kept alive until then, checked once  OK")


def hroutes_of(state):
    from ser2netweb.web.routes import history as hroutes
    return hroutes.calls_of(state)


def test_relay_texts_translated():
    """3.6.1 review: another node's errors as a page's call gets them are in the page's
    language; the REST API's stay English."""
    from ser2netweb import i18n
    from ser2netweb.web.routes import history as hroutes
    from ser2netweb.web.routes import history_nodes as hn

    who = hroutes.Who("op", "operator", "op", "x", False)
    node = hn.Node(id="fleet:c", name="node-c", kind="remote")
    old = hn.Node(id="b", name="node-b", kind="peer", status="old")

    def said():
        return (hn.plain_error(node, who, 502, {"error": "unreachable"})["detail"],
                hn.plain_error(node, who, 413, {"error": "too_large"})["detail"],
                asyncio.run(hn._node_json(None, old, who, "lines", "", ""))[1]["detail"])

    token = i18n.set_language("tr")
    try:
        assert said() == ("node-c yanıt vermiyor", "yanıt çok büyük: daha az kayıt iste "
                          "(limit)", "geçmiş için node-b üzerinde 3.6 gerekir"), said()
    finally:
        i18n.reset(token)
    assert said() == ("node-c does not answer", "the answer is too large: ask for fewer "
                      "records (limit)", "history needs 3.6 on node-b"), said()
    print("another node's errors: in the page's language, English in the REST API  OK")


def main():
    test_relay_texts_translated()
    test_signed_stream()
    test_openapi_and_scope()
    nodes = start_nodes()
    try:
        browsers = nodes["browsers"] = sessions_of(nodes["a"])
        test_cluster(nodes, browsers)
        test_downloads(nodes, browsers)
        test_broken_downloads(nodes)
        test_old_nodes(nodes, browsers)
        test_remote(nodes, browsers)
        test_token_rules(nodes)
        test_overview_and_search(nodes, browsers)
        test_limits_and_nits(nodes)
        test_long_check(nodes)
        test_relay_admission(nodes)
        test_remote_search_and_errors(nodes)
        test_remote_keepalive(nodes)
        test_tls_relays(nodes)
        test_slow_client_through(nodes)
        test_search_busy_nodes(nodes)
        test_token_places(nodes)
        test_head_through(nodes)
        test_history_gate(nodes)
        test_relay_counts_locked(nodes)
        test_open_access(nodes)
    finally:
        stop_nodes(nodes)
    print("\nPASS: the traffic history of other nodes through this one")


if __name__ == "__main__":
    main()
