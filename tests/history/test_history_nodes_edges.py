"""The traffic history of other nodes at its edges (ser2netweb/web/routes/history_nodes.py):
what tests/history/test_history_nodes.py (real nodes over sockets) leaves out - the answers
that go wrong. In this process (tests/_asgi.py), no sockets: the cluster's and Fleet
updates' transports are stand-ins that answer as each case needs.

Checked:
  * the node list: a cluster node reached by two addresses is listed once, a manual node
    that never answered (no id) by its address - for an admin; for others without it -, one
    whose id is no id by a cleaned one, one that does not answer as unreachable; a remote
    node that is also a cluster node once; with the cluster off, a cluster node is no node
    (404);
  * a manual node that answered before and does not now is still that node: unreachable in
    the overview and on its line's page, the session search incomplete, also when only the
    cluster panel asked it before; a look at one of its lines asks that address alone, not
    every manual one; where another way to it works (a second address, a remote node of
    Fleet updates), that one is listed; a node id that ?nodes= names and nobody has leaves
    the search incomplete;
  * the overview: a node whose lines can't be read shows "error" with the reason for an
    admin, without it for others; the archive's last upload blank when it can't be told;
  * the session search: its limit and line refused with the reason, the time range and
    the line applied, a line whose sessions can't be read left out; a remote node's answer
    that is no search, or a search that did not run there, is a failed node, not 0 sessions;
  * what bounds the search: SEARCH_BUDGET_S also within one line of very many sessions, the
    lines in turns (such a line hides no other), one session in memory at a time and the
    `limit` newest matches, a newer search of the same user ends the older one at its next
    session and has its place, the time counted from the reading on;
  * reads of another node: no answer (or not signed) 502, a remote 403 forbidden with what
    it said; downloads and their HEADs: refused there, no answer, a connection error, an
    error status, a framed answer that is no stream - each its own status, the place given
    back; a plain download passed on with its media type (an unknown one as bytes);
  * the traffic a viewer here does not get from a remote node, whatever its token may read:
    an event's meta, a search for blanks and control characters;
  * what the owning node said stays what it said for users who don't get its own text: no
    room (507), a missing package (501), a failure - "does not answer" only when it doesn't;
  * a HEAD of a download through this node: busy while its GET would be;
  * requests for cluster nodes' history: a few of one caller at a time (then 429), fewer in
    all than peer requests have threads, a search over many nodes a part of those;
  * the page of another node's line: this node's redirected; forbidden, unreachable, gone
    (404) and failing nodes each with their text, in the page's language, as the overview's
    notes; its download formats titled in it;
  * the peer-facing call: an unknown role is a viewer, a wrong op 400, a search with a bad
    limit 400, a download for a request that is not signed 403 (its place given back).

Run: python3 tests/history/test_history_nodes_edges.py
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import os
import re
import sys
import time
import types
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from tests import _history_data as data

from starlette.requests import Request
from starlette.responses import JSONResponse

from ser2netweb import i18n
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
        self.targets = TARGETS   # the cluster's nodes, and what each answers (None: nothing)
        self.peers = PEERS
        self.peer = {}     # (ip, op) -> post_peer's answer (or a callable)
        self.peer_stream = None
        self.remote = {}   # (fleet id, op) -> fleet.get's answer, or a NodeError to raise
        self.remote_head = {}
        self.remote_stream = {}
        self.looks = {}    # fleet id -> fleet.look's answer (else: it answers)
        self.asked = []

    def install(self, state):
        world = self
        state.cluster.all_targets = lambda: [dict(t) for t in world.targets]

        async def fetch_peer(t, timeout=2.5):
            world.asked.append(("fetch", t["ip"]))
            return world.peers.get(t["ip"])

        async def post_peer(t, path, fields, timeout=6.0, actor="", signed=False):
            op = dict(fields)["op"] + ("-HEAD" if dict(fields).get(hn.METHOD_FIELD) else "")
            world.asked.append(("peer", t["ip"], op, actor, signed))
            got = world.peer.get((t["ip"], op))
            got = got(dict(fields), actor) if callable(got) else got
            return await got if asyncio.iscoroutine(got) else got

        async def open_stream(t, path, fields, actor="", **_kw):
            world.asked.append(("stream", t["ip"], dict(fields)["op"], actor))
            if isinstance(world.peer_stream, BaseException):
                raise world.peer_stream
            return world.peer_stream

        state.cluster.fetch_peer, state.cluster.post_peer = fetch_peer, post_peer
        state.cluster.open_stream = open_stream

        async def look(fn, fresh=True):
            if fn.id in world.looks:
                return world.looks[fn.id]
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
    assert list(nodes) == [SELF, B, "", "oddnode", C, f"fleet:{FAR}", f"fleet:{LOCKED}"], \
        list(nodes)
    assert nodes[B]["addr"] == "192.0.2.20:8080" and nodes[B]["status"] == "ok", nodes[B]
    silent = nodes[""]   # (the manual one that never answered: known by its address only)
    assert (silent["status"], silent["name"], silent["addr"], silent["lines"]) == (
        "unreachable", "192.0.2.22:8080", "192.0.2.22:8080", []), silent
    st, seen, _ = api(a, "GET", "/api/v1/history/overview", VIEWER)
    silent = next(n for n in seen["nodes"] if n["node"] == "")
    assert (silent["name"], silent["status"]) == ("cluster node", "unreachable"), silent
    assert "192.0.2" not in json.dumps(seen["nodes"][1:]), "addresses are for admins"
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
    print("the nodes: a cluster node by two addresses once, one that never answered by its "
          "address (admins), an id that is none cleaned, the silent one unreachable; a "
          "remote node that is also a cluster node once; the cluster off: no cluster node  OK")


@contextlib.contextmanager
def cluster_of(w, *ips, **answers):
    """The cluster is these manual nodes (no beacon: no id, no name), each answering what
    `answers` has for it (ip_<last part>=...) or nothing."""
    kept = w.targets, w.peers
    w.targets = [{**target(f"192.0.2.{ip}"), "source": "manual"} for ip in ips]
    for t in w.targets:
        del t["id"], t["name"]
    w.peers = {f"192.0.2.{k[3:]}": v for k, v in answers.items()}
    try:
        yield
    finally:
        w.targets, w.peers = kept


def test_manual_node_down(a, w, view_cookie):
    D_UP = {"id": D, "name": "node-d", **CAPS}
    w.peer[("192.0.2.30", "lines")] = {"status": 200, "body": {"lines": [
        {"key": "m-d00000000001", "label": "PLC-D"}]}}
    w.peer[("192.0.2.30", "search")] = {"status": 200, "body": {
        "sessions": [{"sid": 1, "opened": 5, "peer": "10.0.0.5:1"}], "complete": True}}
    for fid in (FAR, DUP):
        w.remote[(fid, "search")] = reply(200, {
            "nodes": [{"status": "ok", "complete": True}], "sessions": []})
    line = "m-d00000000001"

    def seen(path, token=ADMIN):
        st, doc, _ = api(a, "GET", f"/api/v1/history/{path}", token)
        assert st == 200, (path, st, doc)
        return doc

    def listed():
        return [(n["node"], n["name"], n["status"]) for n in seen("overview")["nodes"]
                if n["kind"] == "peer"]

    with cluster_of(w, 30, 31, ip_30=D_UP):
        assert listed() == [(D, "node-d", "ok"), ("", "192.0.2.31:8080", "unreachable")], listed()
        w.asked.clear()
        # its line: only the address that answers as this node is asked (31 is off: waiting
        # for it would take its time-out each time)
        st, _doc, _ = api(a, "GET", f"/api/v1/history/nodes/{D}/{line}/sessions")
        assert [x for x in w.asked if x[0] == "fetch"] == [("fetch", "192.0.2.30")], w.asked
        # ---- it goes down: still that node, by its name, its lines not there now
        w.peers = {}
        assert listed()[0] == (D, "node-d", "unreachable"), listed()
        doc = seen(f"search?address=10.0.0.5&nodes={D}")
        assert doc["sessions"] == [] and doc["complete"] is False, doc
        assert [(n["node"], n["status"], n["complete"]) for n in doc["nodes"]] == [
            (D, "unreachable", False)], doc["nodes"]
        st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/{D}/{line}/events")
        assert st == 502 and doc["error"] == "unreachable", (st, doc)
        st, _h, text = page(a, view_cookie, f"/history/nodes/{D}/{line}")
        assert st == 200 and "node-d does not answer." in text, (st, text[:200])
    # a node nobody could name (never answered) leaves the search incomplete too
    with cluster_of(w, 31):
        doc = seen("search?address=10.0.0.5")
        assert doc["complete"] is False, [(n["name"], n.get("complete")) for n in doc["nodes"]]
    # ---- known by its signed answers to others (the cluster panel): the link has its id
    with cluster_of(w, 33):
        key = cl._target_key(w.targets[0])
        a.state.cluster._links[key] = cl._Link(id="e7e7e7e7e7e7e7e7")
        try:
            assert [x[::2] for x in listed()] == [("e7e7e7e7e7e7e7e7", "unreachable")], listed()
            st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/e7e7e7e7e7e7e7e7/{line}/events")
            assert st == 502 and doc["error"] == "unreachable", (st, doc)
        finally:
            del a.state.cluster._links[key]
    # ---- two ways to it: the one that works
    with cluster_of(w, 30, 32, ip_30=D_UP, ip_32=D_UP):
        assert listed() == [(D, "node-d", "ok")], listed()
        w.peer[("192.0.2.32", "lines")] = w.peer[("192.0.2.30", "lines")]
        for gone, addr in ((30, "192.0.2.32:8080"), (32, "192.0.2.30:8080")):
            w.peers = {k: v for k, v in {"192.0.2.30": D_UP, "192.0.2.32": D_UP}.items()
                       if not k.endswith(str(gone))}
            nodes = [n for n in seen("overview")["nodes"] if n["kind"] == "peer"]
            assert [(n["node"], n["status"], n["addr"]) for n in nodes] == [(D, "ok", addr)], nodes
            st, doc, _ = api(a, "GET", f"/api/v1/history/nodes/{D}")
            assert st == 200 and doc["lines"], (gone, st, doc)
    with cluster_of(w, 34, ip_34={"id": B, "name": "node-b", **CAPS}):   # (fleet:DUP is B too)
        assert f"fleet:{DUP}" not in {n["node"] for n in seen("overview")["nodes"]}
        w.peers = {}
        nodes = {n["node"]: n["status"] for n in seen("overview")["nodes"]}
        assert nodes.get(f"fleet:{DUP}") == "ok" and B not in nodes, nodes
    # ---- ids nobody has: named as not there, the search incomplete - never "0, complete"
    doc = seen(f"search?address=10.0.0.5&nodes={D},self,fleet:none")
    named = {n["node"]: (n["status"], n.get("complete")) for n in doc["nodes"]}
    assert doc["complete"] is False and named == {
        SELF: ("ok", True), D: ("unreachable", False),
        "fleet:none": ("unreachable", False)}, named
    print("a manual cluster node that is down: named with its state, found by its id, the "
          "search incomplete; asked at its own address only; another way to it used; a node "
          "id nobody has leaves the search incomplete  OK")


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


class Alive(dict):
    """A session as the reader gives it, counted while it is alive."""
    now = top = 0

    def __init__(self, *args):
        super().__init__(*args)
        Alive.now += 1
        Alive.top = max(Alive.top, Alive.now)

    def __del__(self):
        Alive.now -= 1


def test_search_bounds(a, w):
    """What a session search costs on a node with a line of very many sessions (a health
    check that connects again and again), which sorts before every other line."""
    from ser2netweb.history.reader import HistoryReader

    busy, small, n = "m-a00000000000", "m-a00000000fff", 300
    early, late = "m-a00000000ffd", "m-a00000000ffe"
    clock = data.Clock(data.START + 10**15)
    for key, count, ip in ((busy, n, "10.9.0.1"), (small, 3, "10.9.0.2")):
        st_ = data._store(a.state.history.folder, key, key, "mapping", clock)
        for i in range(count):
            sid = st_.open_session("raw", f"{ip}:{1000 + i}", "", "")
            st_.close_session(sid, "client-closed", bytes_in=1, bytes_out=1)
        st_.close()
    real, budget_s = HistoryReader.session, hn.SEARCH_BUDGET_S
    delay, reads = [0.0], {"busy": 0}

    def session(self, sid, infos=None):
        if self._src.folder.endswith(busy):
            reads["busy"] += 1
            if delay[0]:
                time.sleep(delay[0])
        got = real(self, sid, infos)
        return Alive(got) if got is not None else None

    async def ask(query, token=VIEWER):
        t0 = time.monotonic()
        st, _h, text = await a._call(
            "GET", f"/api/v1/history/search?nodes=local&{query}", None,
            {"Authorization": f"Bearer {token}"}, "127.0.0.1", "127.0.0.1:8080")
        assert st == 200, (st, text[:300])
        return json.loads(text), t0, time.monotonic()

    run = a.loop.run_until_complete
    HistoryReader.session = session
    try:
        hn.SEARCH_BUDGET_S = 60.0
        doc, _t0, _t1 = run(ask("address=10.9.0.1&limit=1000"))   # (all of it, once)
        assert len(doc["sessions"]) == n and doc["complete"] and not doc["truncated"], reads
        # one session at a time in memory besides the answer's rows (every one of the line
        # was, before)
        assert Alive.top <= 5, f"{Alive.top} sessions held at once"
        # a match on another line, while the busy one (slowed: 4.5 s and more for all of it)
        # takes its time: found, the search ended at its budget and said incomplete
        delay[0], hn.SEARCH_BUDGET_S, reads["busy"] = 0.015, 2.0, 0
        doc, _t0, _t1 = run(ask("address=10.9.0.2"))
        assert [s["peer"] for s in doc["sessions"]] == [f"10.9.0.2:{p}" for p in
                                                        (1002, 1001, 1000)], doc["sessions"]
        assert doc["complete"] is False and doc["truncated"], (doc["complete"], reads)
        assert reads["busy"] < n, f"every session read in spite of the budget: {reads}"
        # a newer search of the same user ends the older one at its next session, and has
        # its place: a third one right after it is not refused as busy
        hn.SEARCH_BUDGET_S, reads["busy"] = 60.0, 0

        async def three():
            jobs = []
            for _ in range(3):
                jobs.append(asyncio.ensure_future(ask(f"address=nobody&line={busy}")))
                await asyncio.sleep(0.3)
            return await asyncio.gather(*jobs)
        first, second, third = run(three())
        assert [d["nodes"][0]["status"] for d, _t0, _t1 in (first, second, third)] == ["ok"] * 3
        assert first[0]["complete"] is False and second[0]["complete"] is False
        assert third[0]["complete"] is True and not third[0]["sessions"], third[0]
        assert first[2] < third[2] and reads["busy"] < 2 * n, \
            f"the older searches went on: {reads['busy']} of {n} sessions a search"
        # what a search shows are the newest of all, every line read: complete, more matched
        # than shown
        delay[0], reads["busy"] = 0.0, 0
        doc, _t0, _t1 = run(ask("address=10.9.0&limit=5"))
        assert [s["peer"] for s in doc["sessions"]] == [
            "10.9.0.2:1002", "10.9.0.2:1001", "10.9.0.2:1000", f"10.9.0.1:{999 + n}",
            f"10.9.0.1:{998 + n}"], doc["sessions"]
        assert doc["truncated"] and doc["complete"], doc
        # also in a line whose newest session opened with the clock set back (a start before
        # NTP): the ones before it are the newest of all, and are not left out for it
        for key, ip, days in ((early, "10.8.0.1", (1, 1, 1)), (late, "10.8.0.2", (2, 2, -9))):
            clock = data.Clock()
            st_ = data._store(a.state.history.folder, key, key, "mapping", clock)
            for i, day in enumerate(days):
                clock.start = data.START + day * 86400 * 10**9
                sid = st_.open_session("raw", f"{ip}:{1000 + i}", "", "")
                st_.close_session(sid, "client-closed", bytes_in=1, bytes_out=1)
                st_.flush().result()
            st_.close()
        doc, _t0, _t1 = run(ask("address=10.8.0&limit=3"))
        assert [s["peer"] for s in doc["sessions"]] == [
            "10.8.0.2:1001", "10.8.0.2:1000", "10.8.0.1:1002"], doc["sessions"]
        assert doc["truncated"] and doc["complete"], doc
        # the budget is the reading's: a slow look at the lines before it takes none of it
        lines = a.state.history.lines

        async def slow_lines():
            await asyncio.sleep(1.2)
            return await lines()
        a.state.history.lines, hn.SEARCH_BUDGET_S = slow_lines, 1.0
        try:
            doc, _t0, _t1 = run(ask(f"line={small}"))
        finally:
            a.state.history.lines = lines
        assert len(doc["sessions"]) == 3, doc
    finally:
        HistoryReader.session = real
        hn.SEARCH_BUDGET_S = budget_s
    assert H.calls_of(a.state).work.held("read") == 0
    print("a search on a line of very many sessions: ends at its budget, the other lines "
          "searched, one session held at a time; a newer one ends the older and has its "
          "place; the newest of all shown, a clock set back or not  OK")


def test_viewer_of_a_remote_node(a, w):
    """A viewer here gets no more of a remote node's line (read with this node's token, which
    may see the traffic there) than of this node's own."""
    events = {"events": [{"no": 4, "ts": 1, "type": "from_device", "sid": 2, "dir": "from",
                          "len": 7, "hex": "01", "meta": {"unit": 1, "tid": 5}},
                         {"no": 5, "ts": 2, "type": "line_event", "sid": 0,
                          "attrs": {"event": "port-open"}}], "content": True}
    w.remote[(FAR, "events")] = reply(200, events)
    base = f"/api/v1/history/nodes/fleet:{FAR}/{data.GATEWAY_KEY}/events"
    st, doc, _ = api(a, "GET", base, VIEWER)
    assert st == 200 and doc["events"] == [
        {"no": 4, "ts": 1, "type": "from_device", "sid": 2, "dir": "from", "len": 7},
        events["events"][1]] and doc["content"] is False, doc
    st, doc, _ = api(a, "GET", base)
    assert st == 200 and doc["events"] == events["events"], doc
    # a search in the traffic, whatever the text: refused here, nothing asked there
    for query in ("q=login", "q=%20", "q=%0D%0A", "q=%09", "q=%1C", "qhex=%20", "can_id=%20"):
        w.asked.clear()
        for path in (base, base.replace("/events", "/export") + "?format=sessions-csv"):
            path += ("&" if "?" in path else "?") + query
            st, doc, _ = api(a, "GET", path, VIEWER)
            assert st == 403 and doc["error"] == "forbidden", (path, st, doc)
        assert not [x for x in w.asked if x[0] == "remote"], (query, w.asked)
    st, _doc, _ = api(a, "GET", base + "?q=&qhex=", VIEWER)   # (no search)
    assert st == 200, st
    print("a viewer and a remote node's line: no meta in the events, no search in the "
          "traffic, blanks and control characters neither  OK")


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


def test_events_encoded():
    """A page of another node's events is encoded piece by piece to JSONResponse's bytes."""
    for body in ({"events": [{"t": 1, "text": "çğ \u2028", "n": None}, [], "x"], "next": "5"},
                 {"events": []}, {}, {"a": {"b": [1, 2]}, "é": 1.5}):
        assert hn._encoded(body) == hn.JSONResponse(body).body, body
    print("a page of events encoded event by event: the same bytes  OK")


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
    for cookie in (admin_cookie, view_cookie):   # (that is all there is to say, once)
        st, _h, text = page(a, cookie, f"/history/nodes/{C}/{K}")
        assert st == 200 and ">node-c does not answer.</div>" in text, (st, text[:300])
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


def test_page_texts(a, w, admin_cookie, view_cookie):
    """What a Turkish page says of another node: nothing of it in English."""
    tr = "; ser2net_lang=tr"

    def problem(cookie, node):
        st, _h, text = page(a, cookie, f"/history/nodes/{node}/{K}")
        assert st == 200 and 'id="history-problem">' in text, (st, text[:200])
        return html.unescape(text.split('id="history-problem">', 1)[1].split("<", 1)[0])

    assert problem(admin_cookie + tr, C) == "node-c yanıt vermiyor."
    assert problem(view_cookie + tr, C) == "node-c yanıt vermiyor."
    # a remote node: why, for an admin (the system's text); a sentence for the others
    w.looks[FAR] = {"status": "unreachable", "detail": "connection refused"}
    assert problem(admin_cookie + tr, f"fleet:{FAR}") == "far yanıt vermiyor: connection refused"
    assert problem(view_cookie + tr, f"fleet:{FAR}") == "far yanıt vermiyor."
    w.looks[FAR] = {"status": "tls-changed", "detail": "another certificate"}
    assert problem(admin_cookie, f"fleet:{FAR}") == "far does not answer: another certificate"
    assert problem(view_cookie, f"fleet:{FAR}") == "far can’t be read now."
    assert problem(view_cookie + tr, f"fleet:{FAR}") == "far şu anda okunamıyor."
    w.looks.clear()
    # All history's notes: the same sentences, chosen by its script
    st, _h, text = page(a, view_cookie + tr, "/history")
    texts = json.loads(html.unescape(text.split('data-texts="', 1)[1].split('"', 1)[0]))
    assert texts["down"] == "{0} yanıt vermiyor." and texts["unread"] == \
        "{0} şu anda okunamıyor.", texts
    # the formats a line of another node can be downloaded in
    w.peer[("192.0.2.20", "line")] = {"status": 200, "body": {"key": K, "label": "far PLC"}}
    st, _h, text = page(a, admin_cookie + tr, f"/history/nodes/{B}/{K}")
    titles = dict(re.findall(r'<option value="([a-z-]+)">([^<]+)</option>', text.split(
        "data-h-format", 1)[1].split("</select>", 1)[0]))
    assert titles["raw"] == "Ham arşiv (.zip)" and titles["text"] == "Metin (iz kaydı biçimi)" \
        and titles["sessions-csv"] == "Oturumlar (CSV)", titles

    # what the page's own calls are refused with
    def said(path, cookie=admin_cookie + tr, method="GET"):
        st, _h, text = a.call(method, "/api/history" + path, headers={"Cookie": cookie})
        return st, json.loads(text)["detail"]
    w.peer_stream = (0, None, None)
    assert said(f"/nodes/{B}/{K}/export?format=csv") == (
        502, "node-b, geçmişi için (imzalı) yanıt vermedi")
    assert said(f"/nodes/{C}/{K}/events") == (502, "cluster'ın isteğine yanıt vermiyor")
    assert said(f"/nodes/{D}/{K}/events") == (404, "böyle bir düğüm yok")
    assert said(f"/nodes/fleet:{LOCKED}/{K}/events")[1].startswith(
        "bu düğümün locked için tuttuğu token onun trafik geçmişini okuyamıyor")
    kept, hn.RELAY_MAX = hn.RELAY_MAX, 0
    try:
        assert said(f"/nodes/{B}/{K}/export?format=csv") == (
            429, "bu düğüm üzerinden diğer düğümlerin 0 indirmesi ya da senin 3 indirmen "
                 "zaten çalışıyor: biraz sonra yeniden dene")
    finally:
        hn.RELAY_MAX = kept
    print("a Turkish page of another node's line: why it can't be read, its formats and what "
          "its calls are refused with, in Turkish  OK")


def test_what_another_node_said(a, w):
    """What the owning node refused a download with, for a user who does not get its own
    text: its status, and a text for its kind."""
    url = f"/api/v1/history/nodes/%s/{data.BUS_KEY}/export?format=sessions-csv"

    def head(path, token=VIEWER):
        return a.call("HEAD", path, headers={"Authorization": f"Bearer {token}"})[0]

    for status, error, own, plain in (
            (507, "insufficient_storage", "only 12 MB are free on the data disk",
             "there is no room on the data disk of {0} for this download now"),
            (501, "unavailable", "BLF files are written through python-can",
             "a package this download needs is missing on {0}"),
            (502, "failed", "no such file: /srv/secret", "{0} could not do it")):
        body = {"error": error, "detail": own}
        w.peer_stream = (200, {"status": status, "body": body}, None)
        w.peer[("192.0.2.20", "export-HEAD")] = {"status": status, "body": body}
        w.remote_stream[(FAR, "export")] = Plain(status if status != 502 else 500, data=body)
        w.remote_head[(FAR, "export")] = reply(status if status != 502 else 500)
        for node, name in ((B, "node-b"), (f"fleet:{FAR}", "far")):
            st, doc, _ = api(a, "GET", url % node)
            assert (st, doc) == (status, body), (node, st, doc)    # (an admin: its own text)
            st, doc, _ = api(a, "GET", url % node, VIEWER)
            assert (st, doc) == (status, {"error": error, "detail": plain.format(name)}), \
                (node, st, doc)
            assert head(url % node) == status, (node, status, head(url % node))
    # one that does not answer is the one that "does not answer"
    w.peer_stream = (0, None, None)
    st, doc, _ = api(a, "GET", url % B, VIEWER)
    assert st == 502 and doc["detail"] == "node-b does not answer", doc
    st, _h, text = a.call("GET", "/api/v1/openapi.json")
    export = json.loads(text)["paths"]["/history/nodes/{node}/{key}/export"]["get"]
    assert "507" in export["responses"], sorted(export["responses"])
    print("no room (507), a missing package (501) and a failure on another node: its status "
          "and a text for it, not \"does not answer\"  OK")


def test_head_of_a_busy_relay(a, w):
    """The History tab's HEAD before a download of another node's line: busy here when the
    GET would find no place, without asking the other node."""
    url = f"/api/v1/history/nodes/{B}/{K}/export?format=csv"
    who = H.Who("api-token", "admin", "api-token", "::1", True)
    w.peer[("192.0.2.20", "export-HEAD")] = {"status": 200, "body": {
        "media_type": "text/csv", "disposition": 'attachment; filename="b.csv"'}}
    slots = [hn._admit(a.state, who) for _ in range(hn.RELAY_PER_CALLER)]
    try:
        assert all(slots), slots
        w.asked.clear()
        for method in ("HEAD", "GET"):
            st, h, _ = a.call(method, url, headers={"Authorization": f"Bearer {ADMIN}"})
            assert st == 429 and header(h, "retry-after") == "2", (method, st, h)
        assert not [x for x in w.asked if x[0] in ("peer", "stream")], w.asked
        slots.pop().release()
        st, h, _ = a.call("HEAD", url, headers={"Authorization": f"Bearer {ADMIN}"})
        assert st == 200 and header(h, "content-type") == "text/csv; charset=utf-8", (st, h)
        assert hn.relays(a.state)["api-token"] == hn.RELAY_PER_CALLER - 1, hn.relays(a.state)
    finally:
        for slot in slots:
            slot.release()
    assert relays_free(a), hn.relays(a.state)
    print("a HEAD of a download through this node: busy (429) while its GET would be, no "
          "place kept  OK")


def test_places_of_peer_requests(a, w, op_cookie, view_cookie):
    """Requests for cluster nodes' history share engine/cluster.py's threads for all peer
    requests with the cluster panel and a remote start or stop: a few at a time, fewer of
    one caller, and a search over many nodes only a part of them."""
    running, top, gate = {}, {}, {}

    async def held(fields, actor):
        for k in (actor, "all", fields["op"]):
            running[k] = running.get(k, 0) + 1
            top[k] = max(top.get(k, 0), running[k])
        try:
            await asyncio.wait_for(gate["open"].wait(), 60)
        finally:
            for k in (actor, "all", fields["op"]):
                running[k] -= 1
        return {"status": 200, "body": {"sessions": [{"sid": 1, "opened": len(w.asked)}],
                                        "next": None, "complete": True}}

    async def ask(headers, path):
        st, h, text = await a._call("GET", path, None, headers, "127.0.0.1", "127.0.0.1:8080")
        return st, dict(h).get("retry-after"), json.loads(text)

    async def settled(want, seconds=30.0):
        """Until `want` requests run (and then a little longer: no more of them)."""
        end = time.monotonic() + seconds
        while running.get("all", 0) < want and time.monotonic() < end:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.5)

    viewer, admin = ({"Authorization": f"Bearer {t}"} for t in (VIEWER, ADMIN))
    rest, web = "/api/v1/history", "/api/history"
    line = f"/nodes/{B}/{K}/sessions"
    w.peer[("192.0.2.20", "sessions")] = held
    wait_s, H.SLOT_WAIT_S = H.SLOT_WAIT_S, 0.5

    async def one_caller():
        gate["open"] = asyncio.Event()
        jobs = [asyncio.ensure_future(ask(viewer, rest + line)) for _ in range(12)]
        await settled(H.USER_READS)
        end = time.monotonic() + 30.0   # (those without a place are refused meanwhile)
        while sum(j.done() for j in jobs) < 12 - H.USER_READS and time.monotonic() < end:
            await asyncio.sleep(0.02)
        gate["open"].set()
        return await asyncio.gather(*jobs)

    async def many_callers():
        gate["open"] = asyncio.Event()
        jobs = [asyncio.ensure_future(ask(headers, base + line)) for headers, base in (
            (viewer, rest), (admin, rest), ({"Cookie": op_cookie}, web),
            ({"Cookie": view_cookie}, web)) for _ in range(3)]
        await settled(H.PEER_READS)
        gate["open"].set()
        return await asyncio.gather(*jobs)

    async def over_many_nodes():
        """A search over ten nodes, a newer one of the same user, and another user's read."""
        gate["open"] = asyncio.Event()
        older = asyncio.ensure_future(ask(viewer, rest + "/search?address=older"))
        await settled(H.PEER_READS // 2)
        newer = asyncio.ensure_future(ask(viewer, rest + "/search?address=newer"))
        await asyncio.sleep(0.3)
        read = asyncio.ensure_future(ask(admin, rest + f"/nodes/{IDS_OF[0]}/{K}/sessions"))
        await settled(H.PEER_READS // 2 + 1)
        during = dict(running)
        gate["open"].set()
        return await asyncio.gather(older, newer, read), during

    try:
        got = a.loop.run_until_complete(one_caller())
        codes = sorted(st for st, _r, _d in got)
        assert top["all"] == H.USER_READS and codes == [200] * H.USER_READS + [429] * (
            12 - H.USER_READS), (top, codes)
        assert all(r == "2" and d["error"] == "busy" for st, r, d in got if st == 429), got
        top.clear()
        got = a.loop.run_until_complete(many_callers())
        assert top["all"] == H.PEER_READS < cl.HTTP_WORKERS - 1, (top, H.PEER_READS)
        assert max(n for k, n in top.items() if k not in ("all", "sessions")) == H.USER_READS, top
        # ---- a search over ten nodes
        IDS_OF = [f"{n:016x}" for n in range(1, 11)]
        top.clear()
        kept = w.targets, w.peers
        w.targets = [target(f"192.0.2.{100 + n}", nid, f"node-{n}")
                     for n, nid in enumerate(IDS_OF)]
        w.peers = {t["ip"]: {"id": t["id"], "name": t["name"], **CAPS} for t in w.targets}
        asked: dict = {}

        async def searched(fields, actor, ip):
            asked.setdefault(ip, []).append(dict(urllib.parse.parse_qsl(
                fields["query"])).get("address"))
            return await held(fields, actor)
        for t in w.targets:
            w.peer[(t["ip"], "search")] = lambda f, who, ip=t["ip"]: searched(f, who, ip)
        w.peer[(w.targets[0]["ip"], "sessions")] = held
        w.remote[(FAR, "search")] = w.remote[(DUP, "search")] = reply(200, {
            "nodes": [{"status": "ok", "complete": True}], "sessions": []})
        try:
            (older, newer, read), during = a.loop.run_until_complete(over_many_nodes())
        finally:
            w.targets, w.peers = kept
        assert top["search"] == H.PEER_READS // 2, top
        assert during.get("sessions") == 1 and read[0] == 200, (during, read)
        assert older[0] == newer[0] == 200 and newer[2]["complete"] is True, newer[2]["nodes"]
        assert len(newer[2]["sessions"]) == 10 and older[2]["complete"] is False, older[2]
        # (a node ends the user's older search for the newer: the older one never comes last)
        assert all(q[-1] == "newer" for q in asked.values()) and len(asked) == 10, asked
        work = H.calls_of(a.state).work
        assert work.held("peer") == 0, work._held
    finally:
        H.SLOT_WAIT_S = wait_s
    print(f"requests for cluster nodes' history: {H.USER_READS} of one caller at a time (then "
          f"429, Retry-After), {H.PEER_READS} in all, a search over many nodes "
          f"{H.PEER_READS // 2} of them; a newer search ends the older  OK")


def test_verify_of_another_node(a, w):
    """The check of a line takes as long as it takes; a node of a release that answers only
    once it is done may take longer than this node waits: that is what is said then."""
    url = f"/api/v1/history/nodes/%s/{K}/verify"
    good = {"ok": True, "status": "verified", "segments": 1}
    w.peer_stream = (200, {"status": 200, "body": good}, None)    # (its answer when done)
    st, doc, _ = api(a, "GET", url % B, VIEWER)
    assert (st, doc) == (200, good), (st, doc)
    w.peer_stream = (200, {"status": 429, "body": {"error": "busy"}}, None)
    st, doc, h = api(a, "GET", url % B, VIEWER)
    assert st == 429 and header(h, "retry-after") == "2", (st, doc, h)
    w.remote_stream[(FAR, "verify")] = Plain(200, {"content-type": "application/json"},
                                             [json.dumps(good).encode()])
    st, doc, _ = api(a, "GET", url % f"fleet:{FAR}", VIEWER)
    assert (st, doc) == (200, good), (st, doc)
    w.remote_stream[(FAR, "verify")] = Plain(404, data={"error": "not_found"})
    st, doc, _ = api(a, "GET", url % f"fleet:{FAR}")
    assert (st, doc) == (404, {"error": "not_found"}), (st, doc)
    w.remote_stream[(FAR, "verify")] = Plain(200, {"content-type": "application/json"},
                                             [b"no JSON"])
    st, doc, _ = api(a, "GET", url % f"fleet:{FAR}", VIEWER)
    assert st == 502 and doc["detail"] == "far could not do it", (st, doc)
    # no answer at once: it does not answer; none within the time this node waits: it works
    w.peer_stream = (0, None, None)
    st, doc, _ = api(a, "GET", url % B, VIEWER)
    assert st == 502 and doc == {"error": "unreachable", "detail": "node-b does not answer"}, doc
    w.remote_stream[(FAR, "verify")] = NodeError("unreachable", "timed out")
    real, late = time.monotonic, [0.0]

    def slow(*_a, **_kw):   # (the clock of a request that waited its time out)
        late[0] += 1000.0
        return real() + late[0]
    # (its module's clock only: the event loop's own goes on)
    hn.time = types.SimpleNamespace(**{**vars(time), "monotonic": slow})
    try:
        said = [api(a, "GET", url % node, token)[:2] for node in (B, f"fleet:{FAR}")
                for token in (VIEWER, ADMIN)]
    finally:
        hn.time = time
    for (st, doc), name in zip(said, ("node-b", "node-b", "far", "far"), strict=True):
        assert st == 502 and doc["error"] == "timeout" and doc["detail"].startswith(
            f"{name} did not answer in time: the check"), (name, st, doc)
    assert relays_free(a), hn.relays(a.state)
    print("a chain check of another node's line: its answer when it comes; one that takes "
          "longer than this node waits is said to go on there  OK")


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
    # what it refuses, in the language of the page that asked (a field of the request), not
    # in this node's own; a REST call's, and one that names none (3.12 and older): English
    wrong = {"op": "events", "key": K, "query": "session=abc", hn.ROLE_FIELD: "operator"}
    turkish = "session bir tam sayıdır, 'abc' değil"
    for own in ("en", "tr"):
        token = i18n.set_language(own)
        try:
            for lang, text in (("tr", turkish), ("en", "session is a whole number, not 'abc'"),
                               (None, "session is a whole number, not 'abc'"),
                               ("xx", "session is a whole number, not 'abc'")):
                resp = call({**wrong, **({hn.LANG_FIELD: lang} if lang else {})})
                doc = json.loads(resp.body)
                assert doc["status"] == 400 and doc["body"]["detail"] == text, (own, lang, doc)
            assert i18n.current() == own, "the request's own language was not put back"
        finally:
            i18n.reset(token)
    sent = [dict(hn._peer_fields("events", K, "", H.Who("u", "viewer", "u", "", rest)))
            for rest in (False, True)]
    assert [f[hn.LANG_FIELD] for f in sent] == ["en", "en"], sent
    token = i18n.set_language("tr")
    try:
        sent = [dict(hn._peer_fields("events", K, "", H.Who("u", "viewer", "u", "", rest)))
                for rest in (False, True)]
    finally:
        i18n.reset(token)
    assert [f[hn.LANG_FIELD] for f in sent] == ["tr", "en"], sent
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
          "or no user a viewer, refusals in the asking page's language, a download not "
          "signed 403 with its place given back  OK")


def main() -> None:
    t0 = time.monotonic()
    test_events_encoded()
    test_reader_after_end()
    with App(config()) as a:
        data.build_all(a.state.history.folder)
        w = World()
        w.install(a.state)
        admin, op, view = (sign_in(a, u) for u in ("admin", "op", "view"))
        test_node_list(a, w)
        test_manual_node_down(a, w, view)
        test_overview_failures(a, w, view)
        test_search(a, w)
        test_search_bounds(a, w)
        test_viewer_of_a_remote_node(a, w)
        test_reads(a, w)
        test_downloads(a, w)
        test_heads(a, w)
        test_what_another_node_said(a, w)
        test_head_of_a_busy_relay(a, w)
        test_places_of_peer_requests(a, w, op, view)
        test_verify_of_another_node(a, w)
        test_node_page(a, w, admin, view)
        test_page_texts(a, w, admin, view)
        test_peer_answer(a)
        with contextlib.suppress(Exception):
            a.loop.run_until_complete(a.state.fleet.stop_task())
    print(f"\nPASS: the traffic history of other nodes at its edges "
          f"({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
