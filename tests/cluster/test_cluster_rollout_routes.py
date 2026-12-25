"""A fleet rollout's routes (web/routes/cluster.py, web/routes/rollout.py), in this process
(tests/_asgi.py): the cluster is a stand-in where the rollout asks peers, this node's
UpdateChecker's peer_install is a stand-in where a peer asks this node (its rules are
tests/updates/test_update_auto.py's), and the rollout's clock is virtual (it never moves here: a
rollout that is started stays where it is).

  * the peer route POST /api/cluster/update/install: no key or another key 403; the raw key
    of a node running 2.8.0 or older 403 "signed-only" (also while legacy authentication
    is on); a malformed request 400 "invalid", nothing asked; each refusal of peer_install
    a signed 400 with its code, its detail (and what it would interrupt); accepted: 200
    with this node's time, peer_install called with the version, the rollout, force, who
    asked on which node and from where; /api/cluster/local lists the cap "rollout";
  * the browser routes (GET /api/cluster/rollout, /rollout-form, POST /rollout,
    /rollout/stop): an operator is refused, an admin needs the CSRF token (the GETs: its
    header); the form lists each node with a tick box or why it can't take the release;
    refusals (nodes at a time, a node that can't, one runs) show the form again with why;
    a start shows the progress, the cluster panel's "Update nodes…" and its progress line;
  * the REST routes (GET / POST /api/v1/updates/rollout, POST .../stop): an admin token's
    (a viewer's and an operator's refused), 400 for what is not a rollout, 409
    cluster_off / not_found / not_eligible (with each node's why) / busy, 202, the stop;
    openapi.json and the feature update-rollout;
  * node_updates: what the fleet view reads of an older node and of a new one.

Run: python3 tests/cluster/test_cluster_rollout_routes.py
"""
import json
import os
import secrets
import time
import urllib.parse

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header
from tests.updates.test_update_rollout import ALL_CAPS, X, Clock, Node, inline

from ser2netweb.engine.cluster import (ACTOR_FIELD, ACTOR_NODE_FIELD, AUTH_HEADER, KEY_HEADER,
                                       canonical_target, format_auth, key_header, parse_auth,
                                       reply_mac, request_mac)
from ser2netweb.updates import rollout as R
from ser2netweb.updates.service import InstallRefused
from ser2netweb.web import auth
from ser2netweb.state import LOG_STDOUT_ENV
from ser2netweb.web.routes.cluster import NODE_CAPS, node_updates

os.environ.setdefault(LOG_STDOUT_ENV, "off")   # (the app's log lines: in its all.log)

PW = "rollout-routes-pass-1"
CSRF = "rollout-routes-csrf"
KEY = "rollout-routes-cluster-key"
ME = "c0ffee0000000002"
SENDER = "5e9de90000000001"
TOKENS = {role: f"s2n_{role}_token_for_the_rollout_tests" for role in ("viewer", "operator",
                                                                       "admin")}


def config(**extra) -> dict:
    return {
        "instance_id": ME,
        "admin_ui": {"node_name": "coordinator"},
        "users": [{"username": u, "password_hash": auth.hash_password(PW), "role": r,
                   "pwd_version": 1} for u, r in (("admin", "admin"), ("op", "operator"))],
        "api_tokens": [{"id": f"{i:016x}", "name": role, "sha256": auth.hash_token(raw),
                        "role": role, "created": 1700000000, "expires": 0}
                       for i, (role, raw) in enumerate(TOKENS.items(), 1)],
        "cluster": {"enabled": True, "key": KEY, "discovery": False},
        "updates": {"mode": "download"},
        **extra}


def sign_in(a: App, user: str) -> str:
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def peer_post(a: App, fields: dict, key: str = KEY, path: str = R.PEER_PATH):
    """A signed POST as a cluster node makes it: (status, JSON, whether the reply is signed
    for it)."""
    body = urllib.parse.urlencode(fields).encode()
    ts, nonce = f"{time.time():.3f}", secrets.token_hex(16)
    sig = request_mac(key, "POST", canonical_target(path, ""), body, SENDER, ME, ts, nonce)
    st, h, text = a.call("POST", path, fields=fields, headers={AUTH_HEADER: format_auth(
        {"from": SENDER, "to": ME, "ts": ts, "nonce": nonce, "sig": sig})})
    reply = parse_auth(header(h, AUTH_HEADER)) or {}
    ok = bool(reply.get("sig")) and reply["sig"] == reply_mac(
        key, nonce, st, text.encode(), reply.get("id", ""), reply.get("now", ""))
    return st, json.loads(text), ok


def api(a: App, method: str, path: str, role: str, body=None):
    st, _h, text = a.call(method, "/api/v1" + path,
                          headers={"Authorization": f"Bearer {TOKENS[role]}"}, json_body=body)
    return st, json.loads(text)


# ---------------------------------------------------------------------------- the peer route
def test_peer_route():
    calls = []
    answer: list = []

    async def peer_install(version, *, actor, node, rollout, force, ip):
        calls.append({"version": version, "actor": actor, "node": node, "rollout": rollout,
                      "force": force, "ip": ip})
        if answer:
            raise answer[0]
        return {"mode": "download", "install": {"state": "downloading", "version": version}}

    rid = "0123456789abcdef"
    fields = {"version": X, "rollout": rid, "force": "1", ACTOR_FIELD: "alice",
              ACTOR_NODE_FIELD: "plant-a"}
    with App(config()) as a:
        a.state.updates.peer_install = peer_install
        # no key, another key, the raw key of a node running 2.8.0 or older
        st, _h, text = a.call("POST", R.PEER_PATH, fields=fields)
        assert st == 403 and json.loads(text)["reason"] == "missing", (st, text)
        st, out, _ok = peer_post(a, fields, key="another-cluster-key")
        assert st == 403 and out["reason"] == "signature", (st, out)
        assert a.state.config.cluster.legacy_auth, "(the default: on)"
        st, _h, text = a.call("POST", R.PEER_PATH, fields=fields,
                              headers={KEY_HEADER: key_header(KEY)})
        assert st == 403 and json.loads(text) == {"error": "forbidden", "reason": "signed-only"}
        assert not calls, "nothing asked of the update checker"
        # malformed: nothing asked
        for bad in ({**fields, "version": "3.3"}, {**fields, "version": f"{X}-rc.1"},
                    {**fields, "rollout": "XYZ"}, {**fields, "force": "yes"}):
            st, out, ok = peer_post(a, bad)
            assert st == 400 and out["error"] == "invalid" and ok, (bad, st, out)
        assert not calls
        # each refusal: a signed 400 with its code and detail
        for code in ("not-allowed", "off", "not-found", "not-installable", "approval-needed",
                     "busy"):
            answer[:] = [InstallRefused(code, f"refused: {code}",
                                        busy=["a capture runs"] if code == "busy" else None)]
            st, out, ok = peer_post(a, fields)
            assert st == 400 and ok and out["ok"] is False and out["error"] == code \
                and out["detail"] == f"refused: {code}", (code, st, out)
            assert ("busy" in out) == (code == "busy") and out.get("busy", ["a capture runs"]) \
                == ["a capture runs"], out
        # accepted
        answer.clear()
        calls.clear()
        before = time.time()
        st, out, ok = peer_post(a, fields)
        assert st == 200 and ok and out["ok"] is True and out["state"] == "downloading", out
        assert before - 1 <= out["at"] <= time.time() + 1, out
        assert calls == [{"version": X, "actor": "alice", "node": "plant-a", "rollout": rid,
                          "force": True, "ip": "127.0.0.1"}], calls
        # without who: the sending node's id stands in
        calls.clear()
        st, out, ok = peer_post(a, {"version": X, "rollout": rid, "force": "0"})
        assert st == 200 and calls[0]["actor"] == "?" and calls[0]["node"] == SENDER \
            and calls[0]["force"] is False, calls
        # the cap, in /api/cluster/local
        assert R.CAP in NODE_CAPS
        path = "/api/cluster/local"
        ts, nonce = f"{time.time():.3f}", secrets.token_hex(16)
        sig = request_mac(KEY, "GET", path, b"", SENDER, ME, ts, nonce)
        st, _h, text = a.call("GET", path, headers={AUTH_HEADER: format_auth(
            {"from": SENDER, "to": ME, "ts": ts, "nonce": nonce, "sig": sig})})
        local = json.loads(text)
        assert st == 200 and R.CAP in local["caps"], local
        for key in ("restarts", "install", "auto", "approval", "last", "peer_install"):
            assert key in local["updates"], (key, local["updates"])
    print("peer route: no key / another key / the raw key refused (signed-only), malformed "
          "400, each refusal a signed 400 with its code, accepted with who, where and the "
          "node's time; the cap rollout  OK")


# ---------------------------------------------------------------------------- the browser
def stand_in(a: App, nodes_of) -> tuple:
    """The cluster as the rollout sees it (its stand-ins on the real ClusterDiscovery), and
    a virtual clock for the rollout."""
    clock = Clock()
    nodes = nodes_of(clock)
    by_addr = {n.addr: n for n in nodes}
    c = a.state.cluster

    def node(t):
        return by_addr[f"{t['ip']}:{t['port']}"]

    async def fetch_peer(t, timeout=2.5):
        return node(t).payload()

    async def post_peer(t, path, fields, timeout=6.0, actor="", *, signed=False):
        assert signed
        return node(t).ask(fields, actor)

    c.all_targets = lambda: [n.target for n in nodes]
    c.fetch_peer = fetch_peer
    c.post_peer = post_peer
    c.peer_state = lambda t: {"auth": "v2" if node(t).signed else "legacy", "problem": "",
                              "previous_key": False}
    c.forget = lambda t=None: None
    r = a.state.rollout
    r.clock, r.sleep, r.offload = clock, clock.sleep, inline
    return clock, {n.name: n for n in nodes}


def markup(page: str, where: str) -> None:
    """The tables' contract of the polled panels (tests/web/test_ui_markup.py), and an id on
    every control (htmx gives the focus back by id after a refresh)."""
    from tests.web.test_ui_markup import check_table_contract, parse

    table = page[page.index('<div class="table-scroll">'):]
    check_table_contract(table[:table.index("</table>") + len("</table>")] + "</div>", where)
    ids = [n.attrs.get("id") for n in parse(page).walk() if n.tag in ("button", "input",
                                                                         "select")]
    assert all(ids) and len(ids) == len(set(ids)), (where, ids)


def two(clock):
    return [Node(clock, "aaaa000000000001", "alpha", "10.0.0.2"),
            Node(clock, "bbbb000000000002", "bravo", "10.0.0.3", caps=["control", "edit"])]


def test_browser_routes():
    with App(config()) as a:
        _clock, nodes = stand_in(a, two)
        admin, op = sign_in(a, "admin"), sign_in(a, "op")
        h_admin = {"Cookie": admin, "X-CSRF-Token": CSRF}
        for method, path in (("GET", "/api/cluster/rollout"), ("GET", "/api/cluster/rollout-form"),
                             ("POST", "/api/cluster/rollout"),
                             ("POST", "/api/cluster/rollout/stop")):
            st, _h, text = a.call(method, path, headers={"Cookie": op, "X-CSRF-Token": CSRF},
                                  fields={} if method == "POST" else None)
            assert st == 403 and "requires the admin role" in text, (path, st, text)
            st, _h, text = a.call(method, path, headers={"Cookie": admin},
                                  fields={} if method == "POST" else None)
            assert st == 403 and "CSRF" in text, (path, st, text)

        st, _h, page = a.call("GET", "/api/cluster/rollout", headers=h_admin)
        assert st == 200 and "No rollout yet." in page and 'hx-trigger="every 2s"' not in page

        # the cluster panel: "Update nodes…" for an admin only
        st, _h, panel = a.call("GET", "/api/cluster/status", headers=h_admin)
        assert st == 200 and 'id="rollout-open"' in panel and X in panel, panel[:2000]
        st, _h, panel = a.call("GET", "/api/cluster/status", headers={"Cookie": op,
                                                                       "X-CSRF-Token": CSRF})
        assert st == 200 and "rollout-bar" not in panel

        # the form: each node with a tick box or why not
        st, _h, form = a.call("GET", "/api/cluster/rollout-form", headers=h_admin)
        assert st == 200 and 'id="panel-title"' in form, form
        markup(form, "the rollout form")
        assert f'<option value="{X}" selected>' in form
        assert 'name="node" value="aaaa000000000001"' in form and \
            'name="canary" value="aaaa000000000001"' in form
        assert 'value="bbbb000000000002"' not in form and \
            "it runs a version before 3.3.0" in form, "bravo can't: before 3.3.0"
        assert f'name="node" value="{ME}"' not in form and \
            "its installation does not install an update and restart by itself" in form, \
            "this node (its installer: none that restarts)"
        st, _h, form = a.call("GET", "/api/cluster/rollout-form", headers={**h_admin,
                                                                           "Cookie": admin
                                                                           + "; ser2net_lang=tr"})
        assert "önceki bir sürümü çalıştırıyor; o sürüm başka bir düğümden" in form, "in Turkish too"

        # refusals: the form again (400, HTML) with why
        for fields, why in (({"version": X, "node": "aaaa000000000001", "batch": "9"},
                             "Nodes at a time: 1 to 5."),
                            ({"version": X, "node": "bbbb000000000002", "batch": "1"},
                             f"Not every node chosen can take {X} now"),
                            ({"version": "99.0.0", "node": "aaaa000000000001", "batch": "1"},
                             "No node’s update check offers 99.0.0 now"),
                            ({"version": X, "batch": "1"}, "Choose one or more nodes.")):
            st, h, text = a.call("POST", "/api/cluster/rollout", fields=fields, headers=h_admin)
            assert st == 400 and why in text and 'id="rollout-form"' in text, (fields, st, text)
            assert header(h, "content-type").startswith("text/html")
        assert not any(r for r in a.state.read_audit() if r["action"].startswith("update_rollout"))

        # started: the progress (it polls itself), the panel's line
        st, h, page = a.call("POST", "/api/cluster/rollout", headers=h_admin, fields={
            "version": X, "node": "aaaa000000000001", "canary": "aaaa000000000001",
            "batch": "2", "force": "1"})
        assert st == 200 and f"Updating the cluster to {X}" in page and \
            'hx-trigger="every 2s"' in page and 'id="rollout-stop"' in page, page
        assert header(h, "hx-trigger") == "refreshCluster"
        markup(page, "the rollout's progress")
        status = a.state.rollout.status()
        assert status["state"] == "running" and status["force"] is True and \
            status["batch"] == 2 and status["by"] == "admin", status
        rec = [r for r in a.state.read_audit() if r["action"] == "update_rollout_start"]
        assert rec and rec[0]["user"] == "admin" and X in rec[0]["detail"], rec
        st, _h, panel = a.call("GET", "/api/cluster/status", headers=h_admin)
        assert 'id="rollout-show"' in panel and 'id="rollout-open"' not in panel, panel[:1500]
        st, _h, form = a.call("GET", "/api/cluster/rollout-form", headers=h_admin)
        assert 'id="rollout-panel"' in form, "while one runs the form shows it"
        st, _h, text = a.call("POST", "/api/cluster/rollout", headers=h_admin, fields={
            "version": X, "node": "aaaa000000000001", "batch": "1"})
        assert st == 400 and "A rollout is under way already" in text, text

        # stop
        st, h, page = a.call("POST", "/api/cluster/rollout/stop", headers=h_admin, fields={})
        assert st == 200 and "Stopping:" in page and 'id="rollout-stop"' not in page, page
        assert a.state.rollout.status()["state"] == "stopping"
        assert nodes["alpha"].asked, "the canary was asked"
        a.loop.run_until_complete(a.state.rollout.stop_task())
    print("browser routes: operators refused, admins with the CSRF token; the form with each "
          "node's why, refusals shown in it, the start, the progress, the panel's line, the "
          "stop  OK")


def test_browser_choices():
    alpha, bravo = "aaaa000000000001", "bbbb000000000002"

    def able(clock):
        return [Node(clock, alpha, "alpha", "10.0.0.2"), Node(clock, bravo, "bravo", "10.0.0.3")]

    def many(clock):
        return [Node(clock, f"cccc{i:012x}", f"n{i}", f"10.0.1.{i}") for i in range(1, 102)]

    # "First" stays on the node that was unticked: the first node chosen goes first
    with App(config()) as a:
        stand_in(a, able)
        h = {"Cookie": sign_in(a, "admin"), "X-CSRF-Token": CSRF}
        # (a refusal draws the form again: "First" is then on a node that is ticked)
        st, _h, page = a.call("POST", "/api/cluster/rollout", headers=h, fields={
            "version": X, "node": bravo, "canary": alpha, "batch": "9"})
        first = [ln for ln in page.splitlines() if 'name="canary"' in ln and " checked" in ln]
        assert st == 400 and len(first) == 1 and f'value="{bravo}"' in first[0], first
        st, _h, page = a.call("POST", "/api/cluster/rollout", headers=h, fields={
            "version": X, "node": bravo, "canary": alpha, "batch": "1"})
        assert st == 200, ("refused", page[page.find("banner"):][:300])
        got = a.state.rollout.status()
        assert [(n["id"], n["canary"]) for n in got["nodes"]] == [(bravo, True)], got
        a.loop.run_until_complete(a.state.rollout.stop_task())
    # this node alone
    with App(config()) as a:
        stand_in(a, able)
        own = a.state.rollout.own()
        a.state.rollout.own = lambda: {**own, "available": True, "offered": X, "updates": {
            **own["updates"], "mode": "notify", "state": "available", "restarts": True}}
        h = {"Cookie": sign_in(a, "admin"), "X-CSRF-Token": CSRF}
        started = []

        async def start(version, ids, *, canary, **kw):
            started.append((ids, canary))
            return {}
        a.state.rollout.start = start
        st, _h, page = a.call("POST", "/api/cluster/rollout", headers=h, fields={
            "version": X, "node": ME, "canary": alpha, "batch": "1"})
        assert st == 200 and started == [([ME], None)], (st, started)
    # more nodes than a rollout takes: said so, on both pages
    with App(config()) as a:
        stand_in(a, many)
        h = {"Cookie": sign_in(a, "admin"), "X-CSRF-Token": CSRF,
             "Content-Type": "application/x-www-form-urlencoded"}
        nodes = [("node", f"cccc{i:012x}") for i in range(1, R.NODES_MAX + 2)]
        for path in ("/api/cluster/rollout", "/api/fleet/action"):
            st, _h, page = a.call("POST", path, headers=h, raw_body=urllib.parse.urlencode(
                [("action", "rollout"), ("version", X), ("batch", "5"), *nodes]).encode())
            assert st == 400 and f"Choose at most {R.NODES_MAX} nodes at a time." in page, (
                path, st, page[page.find("banner"):][:300])
    # a node that left meanwhile, in the page's language
    with App(config()) as a:
        stand_in(a, able)
        h = {"Cookie": sign_in(a, "admin") + "; ser2net_lang=tr", "X-CSRF-Token": CSRF}
        for action, why in (("rollout", "artık düğümlerden biri değil"),
                            ("install", "Düğüm artık bu sayfada değil")):
            st, _h, page = a.call("POST", "/api/fleet/action", headers=h, fields={
                "action": action, "version": X, "node": "dddd000000000009", "batch": "1"})
            assert st == 400 and why in page and "not a node" not in page, (
                action, st, page[page.find("banner"):][:300])
    print("the rollout form: First on an unticked node, this node alone, more than 100 nodes, "
          "a node that left (in Turkish)  OK")


# ---------------------------------------------------------------------------- REST
def test_rest_routes():
    with App(config()) as a:
        stand_in(a, two)
        for role in ("viewer", "operator"):
            st, out = api(a, "GET", "/updates/rollout", role)
            assert st == 403 and out["error"] == "forbidden", (role, st, out)
            st, out = api(a, "POST", "/updates/rollout", role, {"version": X, "nodes": ["x"]})
            assert st == 403 and out["error"] == "forbidden", (role, st, out)
            st, out = api(a, "POST", "/updates/rollout/stop", role, {})
            assert st == 403, (role, st, out)
        st, out = api(a, "GET", "/updates/rollout", "admin")
        assert st == 200 and out == {"state": "none"}, out

        ok = {"version": X, "nodes": ["aaaa000000000001"]}
        for bad in ({**ok, "colour": "red"}, {**ok, "nodes": []}, {**ok, "nodes": "aaaa"},
                    {**ok, "batch": 0}, {**ok, "batch": 6}, {**ok, "batch": True},
                    {**ok, "force": "yes"}, {**ok, "canary": 3}, {"nodes": ["a"]}):
            st, out = api(a, "POST", "/updates/rollout", "admin", bad)
            assert st == 400 and out["error"] == "invalid_request", (bad, st, out)
        st, _h, text = a.call("POST", "/api/v1/updates/rollout", headers={
            "Authorization": f"Bearer {TOKENS['admin']}"}, fields={"version": X})
        assert st == 400 and json.loads(text)["error"] == "invalid_json", (st, text)

        st, out = api(a, "POST", "/updates/rollout", "admin", {**ok, "version": "99.0.0"})
        assert st == 409 and out["error"] == "not_found", out
        st, out = api(a, "POST", "/updates/rollout", "admin",
                      {**ok, "nodes": ["aaaa000000000001", "bbbb000000000002"]})
        assert st == 409 and out["error"] == "not_eligible" and out["nodes"] == {
            "bbbb000000000002": R.WHY_NOT["old"]}, out
        a.state.config.cluster.enabled = False
        st, out = api(a, "POST", "/updates/rollout", "admin", ok)
        assert st == 409 and out["error"] == "cluster_off", out
        a.state.config.cluster.enabled = True

        st, out = api(a, "POST", "/updates/rollout", "admin", {**ok, "batch": 3})
        assert st == 202 and out["state"] == "running" and out["version"] == X and \
            out["batch"] == 3 and out["by"] == "api-token:admin", out
        assert [n["id"] for n in out["nodes"]] == ["aaaa000000000001"] and "format" not in out
        st, out = api(a, "POST", "/updates/rollout", "admin", ok)
        assert st == 409 and out["error"] == "busy", out
        st, got = api(a, "GET", "/updates/rollout", "admin")
        assert st == 200 and got["id"] == a.state.rollout.status()["id"], got
        st, out = api(a, "POST", "/updates/rollout/stop", "admin")
        assert st == 200 and out["state"] == "stopping", out
        rec = [r["action"] for r in a.state.read_audit() if r["action"].startswith("update_rollout")]
        assert rec == ["update_rollout_stop", "update_rollout_start"], rec   # (newest first)
        a.loop.run_until_complete(a.state.rollout.stop_task())

        # openapi.json and the feature
        st, _h, text = a.call("GET", "/api/v1/openapi.json")
        spec = json.loads(text)
        paths = spec["paths"]
        assert set(paths["/updates/rollout"]) == {"get", "post"} and \
            set(paths["/updates/rollout/stop"]) == {"post"}, paths.get("/updates/rollout")
        assert "403" in paths["/updates/rollout"]["get"]["responses"]
        assert "409" in paths["/updates/rollout"]["post"]["responses"]
        assert spec["components"]["schemas"]["Rollout"]["properties"]["nodes"]["items"][
            "properties"]["state"]["enum"] == list(R.NODE_STATES)
        st, _h, text = a.call("GET", "/api/v1/info",
                              headers={"Authorization": f"Bearer {TOKENS['viewer']}"})
        assert "update-rollout" in json.loads(text)["features"]
    print("REST: admin token only, 400 for what is no rollout, 409 not_found / not_eligible "
          "(each node's why) / cluster_off / busy, 202, the stop; openapi.json, the "
          "feature  OK")


def test_node_updates():
    assert node_updates(None) == {} and node_updates([]) == {}
    older = node_updates({"mode": "notify", "state": "available", "latest": X,
                          "kind": "patch", "checked_at": 1.0})
    assert older["latest"] == X and older["peer_install"] is False and older["last"] is None \
        and older["restarts"] is False, older
    new = node_updates({"mode": "download", "state": "available", "latest": X, "kind": "patch",
                        "restarts": True, "install": "idle", "auto": "", "approval": False,
                        "last": {"id": "1" * 16, "to": X, "state": "installed", "at": 5.0,
                                 "detail": "not read"},
                        "peer_install": True})
    assert new["restarts"] and new["peer_install"] and new["last"] == {
        "id": "1" * 16, "to": X, "state": "installed", "at": 5.0}, new
    assert ALL_CAPS[-1] == R.CAP
    print("node_updates: an older node (nothing of a rollout), a new one  OK")


if __name__ == "__main__":
    test_peer_route()
    test_browser_routes()
    test_browser_choices()
    test_rest_routes()
    test_node_updates()
    print("\nPASS: the fleet rollout's routes")
