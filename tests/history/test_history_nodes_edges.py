"""The traffic history of other nodes at its edges (ser2netweb/web/routes/history_nodes.py):
what tests/history/test_history_nodes.py (real nodes over sockets) leaves out - the answers
that go wrong. In this process (tests/_asgi.py), no sockets: the cluster's and Fleet
updates' transports are stand-ins that answer as each case needs.

Checked:
  * the node list: a cluster node reached by two addresses is listed once, a manual node
    that never answered (no id) not at all, one whose id is no id by a cleaned one, one
    that does not answer as unreachable; a remote node that is also a cluster node once;
    with the cluster off, a cluster node is no node (404);
  * the overview: a node whose lines can't be read shows "error" with the reason for an
    admin, without it for others; the archive's last upload blank when it can't be told;
  * the session search: its limit and line refused with the reason, the time range and
    the line applied, a line whose sessions can't be read left out; a remote node's answer
    that is no search, or a search that did not run there, is a failed node, not 0 sessions;
  * reads of another node: no answer (or not signed) 502, a remote 403 forbidden with what
    it said; downloads and their HEADs: refused there, no answer, a connection error, an
    error status, a framed answer that is no stream - each its own status, the place given
    back; a plain download passed on with its media type (an unknown one as bytes);
  * the page of another node's line: this node's redirected; forbidden, unreachable, gone
    (404) and failing nodes each with their text;
  * the peer-facing call: an unknown role is a viewer, a wrong op 400, a search with a bad
    limit 400, a download for a request that is not signed 403 (its place given back).

Run: python3 tests/history/test_history_nodes_edges.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from tests import _history_data as data

from starlette.requests import Request
from starlette.responses import JSONResponse

from ser2netweb.engine import cluster as cl
from ser2netweb.updates.fleetnet import NodeError
from ser2netweb.web import auth
from ser2netweb.web.routes import history as H
from ser2netweb.web.routes import history_nodes as hn

PW = "history-nodes-edges-pass-1"
CSRF = "history-nodes-edges-csrf"
ADMIN, VIEWER = "s2n_hne_admin_token", "s2n_hne_viewer_token"
K = data.MAPPING_KEY
SELF = "4157000000000003"
B, C, D = "b2b2b2b2b2b2b2b2", "c3c3c3c3c3c3c3c3", "d4d4d4d4d4d4d4d4"
FAR, DUP, LOCKED = "f1f1f1f1f1f1f1f1", "f2f2f2f2f2f2f2f2", "f3f3f3f3f3f3f3f3"
CAPS = {"caps": ["history", "control", "edit"], "version": "3.7.1"}


def config() -> dict:
    def user(name, role):
        return {"username": name, "password_hash": auth.hash_password(PW), "role": role,
                "pwd_version": 1}

    def fleet(fid, name, host):
        return {"id": fid, "name": name, "url": f"https://{host}:8443", "token": f"s2n_{name}",
                "tls_sha256": "ab" * 32, "may_install": False}

    return {
        "instance_id": SELF, "admin_ui": {"node_name": "node-a"},
        "users": [user("admin", "admin"), user("op", "operator"), user("view", "viewer")],
        "api_token_hash": auth.hash_token(ADMIN), "api_token_role": "admin",
        "api_tokens": [{"id": "00000000000000d1", "name": "viewer", "role": "viewer",
                        "sha256": auth.hash_token(VIEWER), "created": 1700000000,
                        "expires": 0}],
        "cluster": {"enabled": True, "key": "history-nodes-edges-key", "discovery": False},
        "fleet": {"nodes": [fleet(FAR, "far", "192.0.2.10"), fleet(DUP, "dup", "192.0.2.11"),
                            fleet(LOCKED, "locked", "192.0.2.12")]},
        "mappings": [{"id": data.MAPPING_ID, "name": "PLC-1", "enabled": False,
                      "serial": {"port": "/dev/s2n-hne-1"}, "network": {"port": 47131}},
                     {"id": data.GATEWAY_ID, "name": "Modbus-GW", "enabled": False,
                      "serial": {"port": "/dev/s2n-hne-2"},
                      "network": {"port": 47132, "protocol": "modbus"}}]}


# ---------------------------------------------------------------------------- stand-ins
def target(ip, nid="", name=""):
    return {"id": nid, "ip": ip, "port": 8080, "scheme": "http", "name": name}


TARGETS = [target("192.0.2.20", B, "node-b"),
           target("192.0.2.21", B, "node-b-again"),     # (the same node, another address)
           target("192.0.2.22"),                        # (manual, never answered: no id)
           target("192.0.2.23", "", "odd"),             # (answers with an id that is none)
           target("192.0.2.24", C, "node-c")]           # (does not answer)
PEERS = {"192.0.2.20": {"id": B, "name": "node-b", **CAPS},
         "192.0.2.21": {"id": B, "name": "node-b", **CAPS},
         "192.0.2.23": {"id": "odd node!", "name": "odd", **CAPS}}


class Plain:
    """A remote node's download as fleetnet.Stream has it."""

    def __init__(self, status=200, headers=None, chunks=(), data=None):
        self.status, self.headers, self.data = status, headers or {}, data
        self.chunks = list(chunks)
        self.closed = False

    def read(self, size=65536):
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        self.closed = True


class World:
    """What the stand-in transports answer, set by each test; and what they were asked."""

    def __init__(self):
        self.peer = {}     # (ip, op) -> post_peer's answer (or a callable)
        self.peer_stream = None
        self.remote = {}   # (fleet id, op) -> fleet.get's answer, or a NodeError to raise
        self.remote_head = {}
        self.remote_stream = {}
        self.asked = []

    def install(self, state):
        world = self
        state.cluster.all_targets = lambda: [dict(t) for t in TARGETS]

        async def fetch_peer(t, timeout=2.5):
            return PEERS.get(t["ip"])

        async def post_peer(t, path, fields, timeout=6.0, actor="", signed=False):
            op = dict(fields)["op"] + ("-HEAD" if dict(fields).get(hn.METHOD_FIELD) else "")
            world.asked.append(("peer", t["ip"], op, actor, signed))
            got = world.peer.get((t["ip"], op))
            return got(fields) if callable(got) else got

        async def open_stream(t, path, fields, actor=""):
            world.asked.append(("stream", t["ip"], dict(fields)["op"], actor))
            if isinstance(world.peer_stream, BaseException):
                raise world.peer_stream
            return world.peer_stream

        state.cluster.fetch_peer, state.cluster.post_peer = fetch_peer, post_peer
        state.cluster.open_stream = open_stream

        async def look(fn, fresh=True):
            info = {"id": B if fn.id == DUP else "e5e5e5e5e5e5e5e5" + fn.id[:2],
                    "version": "3.7.1", "features": ["history-fleet"]}
            return {"status": "ok", "info": info,
                    "token": {"history": fn.id != LOCKED}}

        def answer(table, fn, path):
            op = "search" if "/search" in path else "lines" if "/overview" in path else \
                path.rsplit("/", 1)[-1].split("?")[0]
            world.asked.append(("remote", fn.id, op, path))
            got = table.get((fn.id, op))
            if isinstance(got, BaseException):
                raise got
            return got

        async def get(fn, path, limit=0, headers=None, method="GET"):
            return answer(world.remote, fn, path)

        async def head(fn, path, headers=None):
            return answer(world.remote_head, fn, path)

        async def stream(fn, path, headers=None):
            world.asked.append(("headers", dict(headers or {})))
            return answer(world.remote_stream, fn, path)

        state.fleet.look, state.fleet.get = look, get
        state.fleet.head, state.fleet.stream = head, stream


def reply(status, body=None, headers=None):
    return types.SimpleNamespace(status=status, data=body, headers=headers or {})


# ---------------------------------------------------------------------------- helpers
def api(a, method, path, token=ADMIN):
    st, h, text = a.call(method, path, headers={"Authorization": f"Bearer {token}"})
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def sign_in(a, user):
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, (user, st)
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def page(a, cookie, path):
    return a.call("GET", path, headers={"Cookie": cookie})


def poll(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.02)
    return check()


def relays_free(a):
    end = time.monotonic() + 5
    while hn.relays(a.state) and time.monotonic() < end:
        time.sleep(0.02)
    return hn.relays(a.state) == {}


# ---------------------------------------------------------------------------- tests
def test_node_list(a, w):
    w.peer[("192.0.2.20", "lines")] = {"status": 200, "body": {"lines": [
        {"key": "m-b00000000001", "label": "remote PLC"}, "not a line"]}}
    w.peer[("192.0.2.23", "lines")] = {"status": 200, "body": {"lines": []}}
    w.remote[(FAR, "lines")] = reply(200, {"nodes": [{"lines": [{"key": "m-f00000000001"}]}]})
    w.remote[(DUP, "lines")] = reply(200, {"nodes": []})
    st, doc, _ = api(a, "GET", "/api/v1/history/overview")
    assert st == 200, (st, doc)
    nodes = {n["node"]: n for n in doc["nodes"]}
    assert list(nodes) == [SELF, B, "oddnode", C, f"fleet:{FAR}", f"fleet:{LOCKED}"], list(nodes)
    assert nodes[B]["addr"] == "192.0.2.20:8080" and nodes[B]["status"] == "ok", nodes[B]
    assert [x["key"] for x in nodes[B]["lines"]] == ["m-b00000000001"], nodes[B]
    assert nodes["oddnode"]["name"] == "odd" and nodes["oddnode"]["status"] == "ok"
    assert nodes[C]["status"] == "unreachable" and nodes[C]["lines"] == [], nodes[C]
    assert nodes[C]["detail"] == "it does not answer the cluster's request", nodes[C]
    assert [x["key"] for x in nodes[f"fleet:{FAR}"]["lines"]] == ["m-f00000000001"]
    assert nodes[f"fleet:{LOCKED}"]["status"] == "forbidden", nodes[f"fleet:{LOCKED}"]
    me = nodes[SELF]
    assert {x["key"] for x in me["lines"]} >= {K, data.GATEWAY_KEY}, me
    assert all(x["archived"] is None for x in me["lines"]), me["lines"]
    # with the cluster off, a cluster node is no node
    a.state.config.cluster.enabled = False
    try:
        st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/{B}/{K}/events")
        assert st == 404 and doc["detail"] == "no such node", (st, doc)
        st, doc, _ = api(a, "GET", "/api/v1/history/overview")
        assert [n["node"] for n in doc["nodes"]] == [SELF, f"fleet:{FAR}",
                                                     f"fleet:{DUP}", f"fleet:{LOCKED}"], doc
    finally:
        a.state.config.cluster.enabled = True
    print("the nodes: a cluster node by two addresses once, a silent one without an id left "
          "out, an id that is none cleaned, the silent one unreachable; a remote node that "
          "is also a cluster node once; the cluster off: no cluster node  OK")


def test_overview_failures(a, w, view_cookie):
    w.peer[("192.0.2.20", "lines")] = {"status": 500, "body": {"error": "failed",
                                                               "detail": "disk on fire"}}
    w.peer[("192.0.2.23", "lines")] = {"status": 429, "body": "busy there"}
    st, doc, _ = api(a, "GET", "/api/v1/history/overview")
    nodes = {n["node"]: n for n in doc["nodes"]}
    assert nodes[B]["status"] == "error" and nodes[B]["detail"] == "disk on fire", nodes[B]
    assert nodes["oddnode"]["status"] == "busy" and nodes["oddnode"]["detail"] == "HTTP 429"
    st, h, text = a.call("GET", "/api/history/overview",
                         headers={"Cookie": view_cookie, "Accept": "application/json"})
    nodes = {n["node"]: n for n in json.loads(text)["nodes"]}
    assert st == 200 and nodes[B]["status"] == "error" and nodes[B]["detail"] == "", nodes[B]
    assert nodes[B]["addr"] == "" and nodes[SELF]["addr"], nodes   # (admins only)
    # the archive's last upload: blank when it can't be told
    archive = a.state.archive
    try:
        def broken(key):
            raise OSError("the archive's state can't be read")

        a.state.archive = types.SimpleNamespace(last_upload=broken)
        st, doc, _ = api(a, "GET", "/api/v1/history/overview?nodes=local")
        assert [n["node"] for n in doc["nodes"]] == [SELF], doc
        assert all(x["archived"] is None for x in doc["nodes"][0]["lines"])
        a.state.archive = types.SimpleNamespace(last_upload=lambda key: 1767225600)
        st, doc, _ = api(a, "GET", "/api/v1/history/overview?nodes=local")
        assert all(x["archived"] == 1767225600.0 for x in doc["nodes"][0]["lines"]), doc
        a.state.archive = types.SimpleNamespace(last_upload=lambda key: True)
        assert hn.last_archive(a.state, K) is None   # (no time)
        a.state.archive = types.SimpleNamespace()
        assert hn.last_archive(a.state, K) is None
    finally:
        a.state.archive = archive
    print("the overview: a node whose lines fail is an error (busy for 429), the reason for "
          "admins only; the last upload blank when the archive can't tell  OK")


def test_search(a, w):
    for query, said in (("limit=abc", "limit is a whole number, not 'abc'"),
                        ("limit=0", f"limit is from 1 to {hn.SEARCH_MAX}"),
                        ("line=bogus", "line is m-<mapping id> or c-<CAN bus id>")):
        st, doc, _ = api(a, "GET", f"/api/v1/history/search?nodes=local&{query}")
        assert st == 400 and doc == {"error": "validation", "detail": said}, (query, st, doc)
    st, doc, _ = api(a, "GET", "/api/v1/history/search?nodes=local")
    every = doc["sessions"]
    assert {s["key"] for s in every} == {K, data.GATEWAY_KEY, data.BUS_KEY}, every
    st, doc, _ = api(a, "GET", f"/api/v1/history/search?nodes=local&line={data.GATEWAY_KEY}")
    assert doc["sessions"] and {s["key"] for s in doc["sessions"]} == {data.GATEWAY_KEY}
    first = min(s["opened"] for s in every)
    st, doc, _ = api(a, "GET", f"/api/v1/history/search?nodes=local&to={first - 1}")
    assert st == 200 and doc["sessions"] == [] and doc["complete"], doc
    last = max(s["closed"] or s["opened"] for s in every)
    st, doc, _ = api(a, "GET", f"/api/v1/history/search?nodes=local&from={last + 10**9}")
    assert st == 200 and doc["sessions"] == [], doc
    # a line whose sessions can't be read is left out, the others answered
    real = a.state.history.reader

    def reader(key):
        if key == K:
            raise OSError("its folder can't be read")
        return real(key)

    a.state.history.reader = reader
    try:
        st, doc, _ = api(a, "GET", "/api/v1/history/search?nodes=local")
    finally:
        a.state.history.reader = real
    assert st == 200 and {s["key"] for s in doc["sessions"]} == {data.GATEWAY_KEY,
                                                                  data.BUS_KEY}, doc
    # a remote node's answer that is no search, or a search that did not run there
    for answer, status, detail in (
            (reply(200, {"sessions": []}), "error", "far's answer is not a session search"),
            (reply(200, {"nodes": [{"status": "failed"}]}), "error",
             "its search did not run (failed)"),
            (reply(200, {"nodes": [{"status": "error", "detail": "no disk"}]}), "error",
             "no disk"),
            (reply(200, {"nodes": [{"status": "busy"}]}), "busy",
             "too many at a time there: try again in a moment")):
        w.remote[(FAR, "search")] = answer
        st, doc, _ = api(a, "GET", f"/api/v1/history/search?nodes=fleet:{FAR}")
        assert st == 200 and doc["sessions"] == [] and doc["complete"] is False, doc
        (node,) = doc["nodes"]
        assert node["status"] == status and node["detail"] == detail, node
    w.remote[(FAR, "search")] = reply(200, {"nodes": [{"status": "ok", "complete": False}],
                                            "sessions": [{"sid": 1, "opened": 5}]})
    st, doc, _ = api(a, "GET", f"/api/v1/history/search?nodes=fleet:{FAR}")
    assert doc["complete"] is False and doc["sessions"][0]["node"] == f"fleet:{FAR}", doc
    print("the search: limit and line refused, the time range and the line applied, a line "
          "that can't be read left out; a remote answer that is no search or did not run "
          "there is a failed node  OK")


def test_reads(a, w):
    st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/{SELF}/zzz/events")
    assert st == 404 and doc == {"error": "not_found"}, (st, doc)
    st, doc, _ = api(a, "GET", "/api/v1/history/nodes/bad node/" + K)
    assert st == 404, (st, doc)
    w.peer[("192.0.2.20", "events")] = None   # (no answer, or not signed)
    st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/{B}/{K}/events")
    assert st == 502 and doc["detail"] == "node-b did not answer (signed) for its history", doc
    st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/{B}/{K}/events", VIEWER)
    assert st == 502 and doc == {"error": "unreachable", "detail": "node-b does not answer"}
    w.remote[(FAR, "events")] = reply(403, {"error": "forbidden", "detail": "scope missing"})
    st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/fleet:{FAR}/{K}/events")
    assert st == 403 and doc == {"error": "forbidden", "detail": "its token may not read this "
                                 "there: scope missing"}, doc
    w.remote[(FAR, "events")] = reply(403, "no JSON")
    st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/fleet:{FAR}/{K}/events")
    assert st == 403 and doc["detail"] == "its token may not read this there", doc
    w.remote[(FAR, "events")] = NodeError("too-large", "the answer is larger than 8 MiB")
    st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/fleet:{FAR}/{K}/events")
    assert st == 413 and doc["error"] == "too_large", doc
    print("reads of another node: no line key 404, no (signed) answer 502 (its reason for "
          "admins only), a remote 403 forbidden with what it said, too large 413  OK")


def test_downloads(a, w):
    url = f"/api/v1/history/nodes/{B}/{K}/export?format=csv"
    # refused there (a JSON answer instead of the stream), or no answer at all
    w.peer_stream = (200, {"status": 404, "body": {"error": "not_found"}}, None)
    st, doc, _ = api(a, "GET", url)
    assert st == 404 and doc == {"error": "not_found"}, (st, doc)
    w.peer_stream = (0, None, None)
    st, doc, _ = api(a, "GET", url)
    assert st == 502 and doc["detail"] == "node-b did not answer (signed) for its history"
    assert relays_free(a), hn.relays(a.state)
    # a stream that can't be opened: the place is given back, the error goes on
    w.peer_stream = RuntimeError("the connection pool is gone")
    node = a.loop.run_until_complete(hn.find_node(a.state, H.Who("x", "admin", "x", "::1",
                                                                  True), B))
    try:
        a.loop.run_until_complete(hn.node_export(a.state, node, H.Who("x", "admin", "x",
                                                                       "::1", True), K, ""))
    except RuntimeError as e:
        assert "pool is gone" in str(e)
    else:
        raise AssertionError("the error was swallowed")
    assert relays_free(a), hn.relays(a.state)
    # a remote node: a connection error, an error status, a framed answer that is none
    rurl = f"/api/v1/history/nodes/fleet:{FAR}/{K}/export?format=csv"
    w.remote_stream[(FAR, "export")] = NodeError("unreachable", "connection refused")
    st, doc, _ = api(a, "GET", rurl)
    assert st == 502 and doc == {"error": "unreachable", "detail": "connection refused"}, doc
    st, doc, _ = api(a, "GET", rurl.replace("csv", "sessions-csv"), VIEWER)
    assert st == 502 and doc == {"error": "unreachable", "detail": "far does not answer"}, doc
    for status, body, want, said in (
            (403, {"error": "forbidden", "detail": "x"}, 403,
             {"error": "forbidden", "detail": "its token may not read this there"}),
            (500, "<html>", 502, {"error": "failed", "detail": "HTTP 500"}),
            (429, {"error": "busy", "detail": "later"}, 429,
             {"error": "busy", "detail": "later"})):
        stream = Plain(status, data=body)
        w.remote_stream[(FAR, "export")] = stream
        st, doc, _ = api(a, "GET", rurl)
        assert st == want and doc == said, (status, st, doc)
    framed = Plain(200, {"content-type": cl.STREAM_TYPE}, [b"\x00garbage"])
    w.remote_stream[(FAR, "export")] = framed
    st, doc, _ = api(a, "GET", rurl)
    assert st == 502 and doc["detail"].startswith("its answer is not a download: "), doc
    assert relays_free(a) and poll(lambda: framed.closed), "the stream was not closed"
    # a plain download passed on as it comes, with its media type (an unknown one: bytes)
    for ctype, want in (("text/csv", "text/csv; charset=utf-8"),
                        ("application/x-evil", "application/octet-stream")):
        plain = Plain(200, {"content-type": ctype,
                            "content-disposition": 'attachment; filename="../far\x07.csv"'},
                      [b"a,b\r\n", b"1,2\r\n", b"", b"never read\r\n"])
        w.remote_stream[(FAR, "export")] = plain
        st, h, text = a.call("GET", rurl, headers={"Authorization": f"Bearer {ADMIN}"})
        assert st == 200 and text == "a,b\r\n1,2\r\n", (st, text)   # (b"": its end)
        assert header(h, "content-type") == want, h
        assert "far_.csv" in header(h, "content-disposition"), h
        assert relays_free(a) and poll(lambda: plain.closed)   # (on the download's thread)
    sent = [x for x in w.asked if x[0] == "headers"][-1][1]
    assert sent[H.ACTING_HEADER] == "node-a/api-token" and hn._NONCE.fullmatch(
        sent[hn.FRAMED_HEADER]), sent
    audit = [r for r in a.state.read_audit() if r.get("action") == "api_history_export"]
    assert audit and audit[-1]["detail"].startswith(f"far: {K} csv"), audit[-1:]
    print("downloads of another node: refused there, no answer, an error on opening, a "
          "connection error, an error status, a framed answer that is none - each its own "
          "answer and the place given back; a plain one passed on, its type kept or bytes  OK")


def test_heads(a, w):
    def head(path, token=ADMIN):
        st, h, _ = a.call("HEAD", path, headers={"Authorization": f"Bearer {token}"})
        return st, h

    st, _h = head(f"/api/v1/history/nodes/{C}/{K}/export?format=csv")
    assert st == 502, st
    w.peer[("192.0.2.20", "export-HEAD")] = None
    st, _h = head(f"/api/v1/history/nodes/{B}/{K}/export?format=csv")
    assert st == 502, st
    w.peer[("192.0.2.20", "export-HEAD")] = {"status": 500, "body": "boom"}
    st, _h = head(f"/api/v1/history/nodes/{B}/{K}/export?format=csv")
    assert st == 502, st
    w.peer[("192.0.2.20", "export-HEAD")] = {"status": 200, "body": {
        "media_type": "text/csv", "disposition": 'attachment; filename="b.csv"'}}
    st, h = head(f"/api/v1/history/nodes/{B}/{K}/export?format=csv")
    assert st == 200 and header(h, "content-type") == "text/csv; charset=utf-8", (st, h)
    assert 'filename="b.csv"' in header(h, "content-disposition"), h
    rurl = f"/api/v1/history/nodes/fleet:{FAR}/{K}/export?format=csv"
    w.remote_head[(FAR, "export")] = NodeError("tls", "the certificate changed")
    st, _h = head(rurl)
    assert st == 502, st
    for status, want in ((500, 502), (404, 404), (501, 501), (403, 403)):
        w.remote_head[(FAR, "export")] = reply(status)
        st, _h = head(rurl)
        assert st == want, (status, st)
    # (the same answers as a GET's JSON, to see what a HEAD said)
    w.remote_head[(FAR, "export")] = NodeError("tls", "the certificate changed")
    resp = a.loop.run_until_complete(hn.node_head(
        a.state, a.loop.run_until_complete(hn.find_node(a.state, H.Who("v", "viewer", "v",
                                                                        "::1", True),
                                                        f"fleet:{FAR}")),
        H.Who("v", "viewer", "v", "::1", True), K, "format=sessions-csv"))
    assert resp.status_code == 502 and json.loads(resp.body) == {
        "error": "unreachable", "detail": "far does not answer"}, resp.body
    print("HEADs of another node's download: unreachable, no (signed) answer, an error "
          "status, a connection error - each its status; a good one its headers  OK")


def test_reader_after_end():
    reader = hn._Reader()
    reader.end()
    reader.end()   # (once)

    async def run():
        return await reader.run(lambda: b"x")

    try:
        asyncio.run(run())
    except OSError as e:
        assert str(e) == "the download was ended", e
    else:
        raise AssertionError("a read after the end ran")
    assert hn._media("text/plain") == "text/plain; charset=utf-8"
    assert hn._media("application/zip") == "application/zip"
    assert hn._media("image/png") == "application/octet-stream"
    assert hn._filename("attachment; filename*=utf-8''%C3%BCber.log") == "über.log"
    assert hn._filename("attachment") == ""
    print("a relayed download's reader refuses reads after its end; media types and file "
          "names made safe  OK")


def test_node_page(a, w, admin_cookie, view_cookie):
    st, h, _ = page(a, admin_cookie, f"/history/nodes/self/{K}")
    assert st in (302, 303, 307) and header(h, "location").endswith(f"/history/{K}"), (st, h)
    st, _h, text = page(a, admin_cookie, f"/history/nodes/fleet:{LOCKED}/{K}")
    assert st == 200 and "can’t read its traffic history" in text, st
    st, _h, text = page(a, admin_cookie, f"/history/nodes/{C}/{K}")
    assert st == 200 and "does not answer: it does not answer the cluster" in text, st
    st, _h, text = page(a, view_cookie, f"/history/nodes/{C}/{K}")
    assert st == 200 and "does not answer: unreachable" in text, st
    w.peer[("192.0.2.20", "line")] = {"status": 404, "body": {"error": "not_found"}}
    st, _h, text = page(a, admin_cookie, f"/history/nodes/{B}/{K}")
    assert st == 404 and "no traffic history of that mapping" in text, (st, text[:200])
    w.peer[("192.0.2.20", "line")] = {"status": 500, "body": {"error": "failed",
                                                              "detail": "disk on fire"}}
    st, _h, text = page(a, admin_cookie, f"/history/nodes/{B}/{K}")
    assert st == 200 and "did not answer for the history: disk on fire" in text, st
    st, _h, text = page(a, view_cookie, f"/history/nodes/{B}/{K}")
    assert st == 200 and "did not answer for the history: HTTP 500" in text, st
    w.peer[("192.0.2.20", "line")] = {"status": 200, "body": {"key": K, "label": "far PLC",
                                                              "modbus": "weird"}}
    st, _h, text = page(a, admin_cookie, f"/history/nodes/{B}/{K}")
    assert st == 200 and "far PLC" in text and "did not answer" not in text, st
    st, _h, text = page(a, admin_cookie, "/history/nodes/self/bogus")
    assert st == 404, st
    print("another node's line page: this node's redirected, forbidden / unreachable / "
          "failing nodes with their text (the reason for admins), gone 404  OK")


def _peer_request(state):
    scope = {"type": "http", "method": "POST", "path": hn.PEER_PATH, "query_string": b"",
             "headers": [(b"host", b"127.0.0.1:8080")], "client": ("192.0.2.20", 4000),
             "state": {}, "scheme": "http", "server": ("127.0.0.1", 8080), "root_path": "",
             "app": None}
    return Request(scope)


def test_peer_answer(a):
    replies = []

    def reply_(auth_, body):
        replies.append(body)
        return JSONResponse(body, status_code=200)

    def call(form, actor="cluster-peer:node-b/ali"):
        return a.loop.run_until_complete(hn.peer_answer(
            a.state, _peer_request(a.state), None, form, actor, reply_))

    call({"op": "drop", "key": K, hn.ROLE_FIELD: "admin"})
    assert replies[-1] == {"status": 400, "body": {"error": "invalid_request",
                                                   "detail": "op and key"}}, replies[-1]
    call({"op": "events", "key": "zzz", hn.ROLE_FIELD: "admin"})
    assert replies[-1]["status"] == 400, replies[-1]
    call({"op": "search", "key": "", "query": "limit=abc", hn.ROLE_FIELD: "admin"})
    assert replies[-1] == {"status": 400, "body": {
        "error": "validation", "detail": "limit is a whole number, not 'abc'"}}, replies[-1]
    # an unknown role is a viewer: no content (a search in the traffic refused)
    resp = call({"op": "events", "key": K, "query": "q=secret", hn.ROLE_FIELD: "root"})
    doc = json.loads(resp.body)
    assert doc["status"] == 403 and doc["body"]["error"] == "forbidden", doc
    resp = call({"op": "events", "key": K, "query": "q=secret", hn.ROLE_FIELD: "operator"},
                actor="cluster-peer")   # (no user named: the least)
    assert json.loads(resp.body)["status"] == 403
    # a download for a request that is not signed: refused, its place given back
    real = a.state.cluster.stream_signer
    a.state.cluster.stream_signer = lambda auth_: None
    try:
        call({"op": "export", "key": K, "query": "format=csv", hn.ROLE_FIELD: "operator"})
    finally:
        a.state.cluster.stream_signer = real
    assert replies[-1] == {"status": 403, "body": {"error": "forbidden",
                                                   "detail": "signed requests only"}}
    work = H.calls_of(a.state).work
    end = time.monotonic() + 5
    while work.held("download") and time.monotonic() < end:
        time.sleep(0.02)
    assert work.held("download") == 0, "the download's place was kept"
    print("the peer-facing call: a wrong op or key 400, a bad search 400, an unknown role "
          "or no user a viewer, a download not signed 403 with its place given back  OK")


def main() -> None:
    t0 = time.monotonic()
    test_reader_after_end()
    with App(config()) as a:
        data.build_all(a.state.history.folder)
        w = World()
        w.install(a.state)
        admin, view = sign_in(a, "admin"), sign_in(a, "view")
        test_node_list(a, w)
        test_overview_failures(a, w, view)
        test_search(a, w)
        test_reads(a, w)
        test_downloads(a, w)
        test_heads(a, w)
        test_node_page(a, w, admin, view)
        test_peer_answer(a)
        with contextlib.suppress(Exception):
            a.loop.run_until_complete(a.state.fleet.stop_task())
    print(f"\nPASS: the traffic history of other nodes at its edges "
          f"({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
