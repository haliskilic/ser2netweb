"""The Fleet updates page's logic (ser2netweb/updates/fleet.py) against stand-in nodes in
this process: the remote nodes' requests (fleetnet.call / certificate) answered by a script,
the LAN cluster's nodes by a stand-in cluster, this node's update check by a stand-in; the
configuration, the audit log and config.json are the real ones of an AppState in a temporary
folder.

  * what a remote node says (look): its GET /api/v1/info refused (403), not a ser2netweb
    answer, an update check that fails (a node before 3.3.0: none), a changed certificate;
    the answers reused for FRESH_S unless asked fresh, one look at a time; what its token
    may do (3.5.0's "caller", or an older node's GET /api/v1/updates/rollout, asked once
    per token);
  * a rollout's requests to a remote node (payload, ask_install): a check first when its
    check does not offer the release yet, the answers busy / refused / unreachable;
  * the actions: refused (an unknown action or release, no node, a node of no page, one
    under way); refresh, check, approve, install on this node, on cluster nodes (the signed
    requests, their answers) and on remote nodes (their REST answers); a node that can't
    (monitor only, off, by hand: its command) or offers another release is skipped; a
    remote node that is this node is asked once, this node last; a node removed
    meanwhile; one node's bug fails only its own result; the audit lines (fleet_check,
    fleet_approve, fleet_install) and the log; an action and a scan ended by stop_task;
  * a node's odd answer is its own row's error; two actions started at the same time (the
    second is busy); a node removed while the nodes are asked; the clock set back; a
    rollout to a node behind a proxy with another clock; config.json that can't be written;
  * adding a node: every refusal (address, token, a node already there, full, the
    fingerprint, plain HTTP, the certificate, the token, not a ser2netweb), two adds of
    one address at the same time (one is added), config.json and the audit (fleet_node_add);
    removing one, confirming its certificate (a race with its removal);
  * the probe of an address and the enrolment (a token made on the node): the scopes sent
    (3.5.0's "scope", 3.6.0's "scopes", an older node asked again for its fleet scope),
    each refusal, the credentials cleared once sent;
  * the scan: a range refused, a real scan of 127.0.0.1 on a stand-in's port (this node's
    own address marked), busy while one runs, a scan that fails, the audit (fleet_scan).

Run: python3 tests/updates/test_fleet_actions.py
"""
import asyncio
import contextlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import _close_loggers

from ser2netweb import layout
from ser2netweb.config import FLEET_NODES_MAX, AppConfig, ConfigStore, FleetNode
from ser2netweb.engine.cluster import peer_addr
from ser2netweb.state import LOG_STDOUT_ENV, AppState
from ser2netweb.updates import fleetnet, howto
from ser2netweb.updates.fleet import (FRESH_S, WHY_TEXT, Fleet, FleetRefused, addr_of,
                                      summary_of)
from ser2netweb.updates.fleetnet import NodeError, Reply
from ser2netweb.updates.rollout import PEER_PATH, REMOTE
from ser2netweb.updates.service import InstallRefused

os.environ.setdefault(LOG_STDOUT_ENV, "off")
NEW = "9.9.9"
SELF_ID = "5e1f000000000001"
FP_A, FP_B = "aa" * 32, "bb" * 32
A_URL, B_URL, C_URL = "https://a.example:8443", "http://10.0.0.2:8080", "https://c.example:9443"
A_ID, B_ID, C_ID = "a000000000000001", "b000000000000002", "c000000000000003"


# ---------------------------------------------------------------------------- stand-ins
def reply(status, data=None, *, date=None, fp=FP_A, tls="pinned"):
    return Reply(status, data, date, fp, tls)


def info(name="line-a", node_id="1d" * 8, *, scopes=("fleet-update",), role="operator",
         caller=True, features=("update-install",), version="3.6.0"):
    out = {"version": version, "api": "v1", "name": name, "id": node_id,
           "features": [*features, 7]}
    if caller:
        out["caller"] = {"role": role, "scope": scopes[0] if scopes else "",
                         "scopes": list(scopes)}
    return out


def updates(mode="notify", state="available", latest=NEW, *, available=True, restarts=True,
            auto="", kind="windows-service"):
    return {"mode": mode, "state": state, "latest": {"version": latest, "kind": "minor"},
            "install": {"state": "idle", "available": available, "restarts": restarts,
                        "kind": kind, "why": "" if available else "installed by pip",
                        "auto": {"state": auto, "ring": {"ring": "early"}}},
            "ring_wait_days": 3}


class Net:
    """The remote nodes as Fleet's blocking requests see them: answers by (url, method,
    path) - a Reply, a NodeError (raised), or a function of the request's body giving
    one -; certificates by url. Every request is kept (calls), with its body as sent."""

    def __init__(self):
        self.answers = {}
        self.certs = {}
        self.calls = []
        self.bodies = []      # the body objects themselves (cleared after an enrolment?)
        self.gate = None      # an asyncio.Event every request waits for, when set

    def serve(self, url, *, node_info=None, node_updates=None, rollout=None):
        self.answers[(url, "GET", "/api/v1/info")] = reply(200, node_info or info())
        self.answers[(url, "GET", "/api/v1/updates")] = reply(
            200, node_updates if node_updates is not None else updates())
        if rollout is not None:
            self.answers[(url, "GET", "/api/v1/updates/rollout")] = reply(rollout, {})

    def paths(self, url=None):
        return [(m, p) for u, m, p, *_ in self.calls if url is None or u == url]

    async def offload(self, fn, /, *args, **kw):
        if self.gate is not None:
            await self.gate.wait()
        await asyncio.sleep(0)   # (others run meanwhile, as with a worker thread)
        if fn is fleetnet.certificate:
            got = self.certs[args[0]]
        else:
            assert fn is fleetnet.call, fn
            url, method, path = args
            body = kw.get("body")
            self.calls.append((url, method, path, kw.get("token"),
                               json.loads(json.dumps(body)) if body is not None else None))
            self.bodies.append(body)
            got = self.answers.get((url, method, path))
            if got is None:
                got = NodeError("unreachable", f"no answer for {method} {path}")
            if callable(got):
                got = got(body)
        if isinstance(got, BaseException):
            raise got
        return got


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Updates:
    """This node's update check (UpdateChecker) as the fleet view and its actions use it."""

    def __init__(self, *, mode="notify", offer=NEW, available=True, restarts=True,
                 approval=False):
        self.mode, self.offer, self.available = mode, offer, available
        self.restarts, self.approval = restarts, approval
        self.settings = types.SimpleNamespace(mode=mode, ring="main", ring_wait_days=7)
        self.calls = []
        self.check = ({"state": "available", "latest": {"version": NEW}}, True)
        self.refuse = None

    def summary(self):
        return {"mode": self.mode, "state": "available" if self.offer else "current",
                "latest": self.offer, "restarts": self.restarts, "approval": self.approval}

    def offered(self):
        return {"state": "available", "latest": {"version": self.offer}} if self.offer \
            else None

    def install_status(self, public=True):
        return {"available": self.available, "restarts": self.restarts,
                "why": "" if self.available else "installed by pip"}

    async def refresh(self, force=False):
        self.calls.append(("refresh", force))

    async def check_now(self):
        self.calls.append(("check",))
        if isinstance(self.refuse, BaseException):
            raise self.refuse
        return self.check

    async def approve(self, version, *, by, ip):
        self.calls.append(("approve", version, by, ip))
        if isinstance(self.refuse, BaseException):
            raise self.refuse

    async def install(self, version, *, by, force=False, ip):
        self.calls.append(("install", version, by, force, ip))
        if isinstance(self.refuse, BaseException):
            raise self.refuse


class Cluster:
    """The LAN cluster as the fleet view uses it: targets, their /api/cluster/local
    answers, the signed requests (post_peer) and their answers."""

    def __init__(self, own=("192.168.7.10", 8080, "http")):
        self.targets = []
        self.local = {}      # addr -> /api/cluster/local answer
        self.answer = {}     # (addr, path) -> answer of post_peer
        self.posts = []
        self.forgot = []
        self.own = own

    def add(self, ip, port, data):
        t = {"ip": ip, "port": port, "id": data.get("id", "") if data else "", "name": ""}
        self.targets.append(t)
        self.local[peer_addr(ip, port)] = data
        return t

    def all_targets(self):
        return list(self.targets)

    def forget(self, t):
        self.forgot.append(peer_addr(t["ip"], t["port"]))

    async def fetch_peer(self, t):
        return self.local.get(peer_addr(t["ip"], t["port"]))

    def peer_state(self, _t):
        return {"auth": "v2"}

    async def post_peer(self, target, path, fields, *, actor, signed):
        addr = peer_addr(target["ip"], target["port"])
        self.posts.append((addr, path, dict(fields), actor, signed))
        return self.answer.get((addr, path))

    def advertised(self):
        return self.own


def node(node_id, url, *, name="", token="s2n_token_x", fp="", plain=False, may=True):
    return {"id": node_id, "name": name or node_id[:4], "url": url, "token": token,
            "tls_sha256": fp, "plain_http_trusted": plain, "may_install": may}


@contextlib.contextmanager
def fleet_of(*nodes, cluster=False, **upd):
    """An AppState (temporary folder) with these remote nodes, its fleet's requests going
    to a Net, its cluster a stand-in (on when `cluster`), its update check a stand-in."""
    tmp = tempfile.mkdtemp(prefix="s2n-fleet-")
    cfg = AppConfig.from_dict({"instance_id": SELF_ID, "admin_ui": {"node_name": "here"},
                               "fleet": {"nodes": list(nodes)}})
    st = AppState(ConfigStore(os.path.join(tmp, "config.json")), cfg)
    lines = []
    log = st.log
    st.log = lambda msg: (lines.append(msg), log(msg))[1]
    st.lines = lines
    st.cluster = Cluster()
    st.updates = Updates(**upd)
    if cluster:
        st.config.cluster.enabled, st.config.cluster.key = True, "k" * 32
    net, clock = Net(), Clock()
    f = Fleet(st, clock=clock)
    f.offload = net.offload
    st.fleet = f
    # (installed by pip, whatever runs the test: the command this node shows is pip's)
    kept = howto.install_kind
    howto.install_kind = lambda kind=None, root="/": layout.PIP if kind is None else kept(
        kind, root)
    try:
        yield st, f, net, clock
    finally:
        howto.install_kind = kept
        _close_loggers()
        shutil.rmtree(tmp, ignore_errors=True)


def audits(st, action):
    """The audit records of `action`, oldest first."""
    return [r for r in reversed(st.read_audit()) if r["action"] == action]


def saved_nodes(st):
    with open(st.store.path, encoding="utf-8") as fh:
        return json.load(fh).get("fleet", {}).get("nodes", [])


async def acted(f, action, keys, **kw):
    """act() and wait for its end: the status."""
    kw.setdefault("by", "admin")
    kw.setdefault("ip", "192.0.2.9")
    await f.act(action, keys, **kw)
    await f.wait()
    return f.status()


def results(status):
    return {n["key"]: (n["state"], n["detail"]) for n in status["nodes"]}


# ---------------------------------------------------------------------------- look
def test_look():
    async def go(st, f, net, clock):
        a = f.node(A_ID)
        # a refused token, then a node that answers something else
        net.answers[(A_URL, "GET", "/api/v1/info")] = reply(403, {"error": "forbidden"})
        seen = await f.look(a)
        assert (seen["status"], seen["fingerprint"], seen["ok_at"]) == (
            "token-refused", FP_A, None), seen
        assert "403" in seen["detail"] and seen["info"] is None
        net.answers[(A_URL, "GET", "/api/v1/info")] = reply(500, None)
        seen = await f.look(a)
        assert (seen["status"], seen["detail"]) == (
            "not-ser2netweb", "GET /api/v1/info answered 500"), seen
        net.answers[(A_URL, "GET", "/api/v1/info")] = reply(200, ["not", "an", "object"])
        assert (await f.look(a))["detail"] == "not a ser2netweb answer"
        net.answers[(A_URL, "GET", "/api/v1/info")] = reply(200, {"version": 3})
        assert (await f.look(a))["status"] == "not-ser2netweb"
        # an answer: what is kept of it is cut and typed
        long_info = info(name="n" * 200)
        long_info["version"] = "3.6.0 " + "x" * 100
        net.serve(A_URL, node_info=long_info)
        seen = await f.look(a)
        assert seen["status"] == "ok" and seen["ok_at"] == clock.t, seen
        assert len(seen["info"]["version"]) == 40 and len(seen["info"]["name"]) == 64
        assert seen["info"]["features"] == ["update-install"], "only strings"
        assert seen["token"] == {"role": "operator", "scope": "fleet-update",
                                 "scopes": ["fleet-update"], "install": True,
                                 "history": False, "full": False}, seen["token"]
        # its update check fails: an error (with when it last answered); a node before
        # 3.3.0 has none (404): reachable, without updates
        clock.t += 100
        net.answers[(A_URL, "GET", "/api/v1/updates")] = reply(500, {})
        seen = await f.look(a)
        assert (seen["status"], seen["detail"], seen["ok_at"]) == (
            "error", "GET /api/v1/updates answered 500", clock.t - 100), seen
        net.answers[(A_URL, "GET", "/api/v1/updates")] = reply(404, {})
        seen = await f.look(a)
        assert seen["status"] == "ok" and seen["updates"] is None, seen
        # a changed certificate: its fingerprint kept for the admin to compare
        net.answers[(A_URL, "GET", "/api/v1/info")] = NodeError(
            "tls-changed", "another certificate", fingerprint=FP_B)
        seen = await f.look(a)
        assert (seen["status"], seen["fingerprint"]) == ("tls-changed", FP_B), seen
        # reused within FRESH_S unless asked fresh; asked again after it, or for another URL
        net.serve(A_URL)
        await f.look(a)
        n = len(net.calls)
        clock.t += FRESH_S - 1
        assert (await f.look(a, fresh=False))["status"] == "ok" and len(net.calls) == n
        clock.t += 2
        await f.look(a, fresh=False)
        assert len(net.calls) == n + 2, net.paths()
        # one look at a time: two at once share the requests
        n = len(net.calls)
        one, two = await asyncio.gather(f.look(a), f.look(a))
        assert one is two and len(net.calls) == n + 2, net.paths()[n:]

    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("look: a refused token, not a ser2netweb answer, a failed update check (none "
          "before 3.3.0), a changed certificate (its fingerprint); reused for FRESH_S, one "
          "look at a time  OK")


def test_token_power():
    async def go(st, f, net, clock):
        a = f.node(A_ID)
        # 3.5.0 and later say it: an unknown role is a viewer's; scopes not a list: its scope
        odd = info()
        odd["caller"] = {"role": "root", "scope": "fleet-monitor", "scopes": "fleet-update"}
        net.serve(A_URL, node_info=odd)
        assert (await f.look(a))["token"] == {
            "role": "viewer", "scope": "fleet-monitor", "scopes": ["fleet-monitor"],
            "install": False, "history": False, "full": False}
        full = info(role="admin", scopes=())
        net.serve(A_URL, node_info=full)
        tok = (await f.look(a))["token"]
        assert tok["install"] and tok["full"] and tok["scopes"] == [], tok
        hist = info(scopes=("fleet-monitor", "history-read"))
        net.serve(A_URL, node_info=hist)
        tok = (await f.look(a))["token"]
        assert tok["history"] and not tok["install"], tok
        # an older node: GET /api/v1/updates/rollout (an admin's token may read it), once
        # per token (never the token itself kept)
        net.serve(A_URL, node_info=info(caller=False), rollout=200)
        tok = (await f.look(a))["token"]
        assert tok["role"] == "admin" and tok["install"] and tok["full"], tok
        assert a.token not in json.dumps(tok) and len(tok["for"]) == 16
        assert net.paths(A_URL).count(("GET", "/api/v1/updates/rollout")) == 1
        await f.look(a)
        assert net.paths(A_URL).count(("GET", "/api/v1/updates/rollout")) == 1, "kept"
        a.token = "s2n_another_token"
        net.answers[(A_URL, "GET", "/api/v1/updates/rollout")] = reply(403, {})
        tok = (await f.look(a))["token"]
        assert net.paths(A_URL).count(("GET", "/api/v1/updates/rollout")) == 2
        assert tok["role"] == "viewer" and not tok["install"] and not tok["full"], tok
        assert not f.can_install(a, await f.look(a))

    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("a token's power: 3.5.0's caller (an unknown role a viewer's, a full admin token, "
          "History: read), an older node's GET /api/v1/updates/rollout asked once per "
          "token  OK")


# ---------------------------------------------------------------------------- a rollout's requests
def test_rollout_requests():
    async def go(st, f, net, clock):
        assert await f.payload("f" * 16) is None
        assert await f.ask_install("f" * 16, NEW, force=False, by="x") is None
        # it does not answer: None (a rollout waits: it restarts)
        net.answers[(A_URL, "GET", "/api/v1/info")] = NodeError("unreachable", "refused")
        assert await f.payload(A_ID) is None
        assert await f.ask_install(A_ID, NEW, force=False, by="x") is None
        # reachable without an update check (before 3.3.0): no payload
        net.serve(A_URL)
        net.answers[(A_URL, "GET", "/api/v1/updates")] = reply(404, {})
        assert await f.payload(A_ID) is None
        net.serve(A_URL)
        got = await f.payload(A_ID)
        assert got["id"] == REMOTE + A_ID and got["version"] == "3.6.0", got
        assert got["updates"]["latest"] == NEW and got["updates"]["peer_install"], got
        # monitor only: not asked to install
        net.serve(B_URL)
        out = await f.ask_install(B_ID, NEW, force=False, by="x")
        assert out["ok"] is False and out["error"] == "not-allowed", out
        assert ("POST", "/api/v1/updates/install") not in net.paths(B_URL)
        # its check offers it: installed at once, at the node's clock
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = reply(202, {}, date=1234.0)
        n = len(net.calls)
        assert await f.ask_install(A_ID, NEW, force=True, by="x") == {"ok": True, "at": 1234.0}
        assert net.paths(A_URL)[n:][-1] == ("POST", "/api/v1/updates/install")
        assert net.calls[-1][4] == {"version": NEW, "force": True, "drop_live": True}
        assert ("POST", "/api/v1/updates") not in net.paths(A_URL)[n:]
        # a node before 3.12.1 does not know drop_live: asked once more without it
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = lambda body: reply(
            400, {"error": "invalid_request", "detail": "unknown field(s): drop_live"}) \
            if "drop_live" in body else reply(202, {}, date=1234.0)
        assert await f.ask_install(A_ID, NEW, force=False, by="x") == {"ok": True, "at": 1234.0}
        assert net.calls[-1][4] == {"version": NEW, "force": False}
        # another release: a check first; an answer without a date: this node's clock
        net.answers[(A_URL, "POST", "/api/v1/updates")] = reply(200, {})
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = reply(200, {})
        n = len(net.calls)
        assert await f.ask_install(A_ID, "9.9.10", force=False, by="x") == {
            "ok": True, "at": clock.t - 5.0}
        assert net.paths(A_URL)[n:][-2:] == [("POST", "/api/v1/updates"),
                                             ("POST", "/api/v1/updates/install")]
        # refusals: its code, its detail, what is busy there (text only, at most 20)
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = reply(409, {
            "error": "busy", "detail": "a  session\nruns", "busy": ["COM3", 5] + ["x"] * 30})
        out = await f.ask_install(A_ID, NEW, force=False, by="x")
        assert (out["error"], out["detail"], len(out["busy"])) == ("busy", "a session runs", 20)
        assert out["busy"][0] == "COM3" and out["busy"][1] == "x", out
        for err, code in (("approval_needed", "approval-needed"), ("forbidden", "not-allowed"),
                          ("not_installable", "not-installable"), ("what", "refused")):
            net.answers[(A_URL, "POST", "/api/v1/updates/install")] = reply(409, {
                "error": err})
            out = await f.ask_install(A_ID, NEW, force=False, by="x")
            assert (out["ok"], out["error"], out["detail"]) == (False, code, "HTTP 409"), out
            assert "busy" not in out
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = NodeError("unreachable", "x")
        assert await f.ask_install(A_ID, NEW, force=False, by="x") is None

    with fleet_of(node(A_ID, A_URL, fp=FP_A),
                  node(B_ID, B_URL, plain=True, may=False)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("a rollout's requests to a remote node: no answer is None, monitor only is not "
          "asked, a check first for a release its check does not offer, the node's clock, "
          "busy / refused with their codes  OK")


# ---------------------------------------------------------------------------- the view
def test_view():
    assert addr_of("https://[fd00::5]:8443") == "[fd00::5]:8443"
    assert addr_of("ftp://" + "x" * 100) == ("ftp://" + "x" * 100)[:80], "shown as given"
    s = summary_of({"mode": "auto", "state": "available", "latest": {"version": NEW},
                    "install": {"available": False, "restarts": True,
                                "auto": {"state": "approval-needed"}},
                    "how": {"kind": "pip", "commands": ["pip install -U ser2netweb"]}},
                   can_install=True)
    assert s["approval"] and not s["peer_install"] and s["peer_manage"], s
    assert s["how"]["commands"] == ["pip install -U ser2netweb"], s
    assert summary_of("junk", can_install=True)["mode"] == "" and summary_of(
        None, can_install=False)["how"] is None

    async def go(st, f, net, clock):
        net.serve(A_URL)
        net.serve(B_URL, node_info=info(name="line-b"))
        net.answers[(C_URL, "GET", "/api/v1/info")] = NodeError("unreachable", "timed out")
        rows = {r["key"]: r for r in await f.survey(fresh=True)}
        me = rows[SELF_ID]
        # this node: installed by pip, its check offers a release: the command to run
        assert me["kind"] == "self" and not me["self_update"], me
        assert me["how"]["kind"] == layout.PIP and me["install_kind"] == layout.PIP, me
        assert me["how"]["commands"][-1].endswith(" ser2netweb"), me["how"]
        assert me["install_why"] == "installed by pip" and me["ring"] == "main"
        assert me["can"]["install"] == "by-hand" and me["can"]["check"] == "", me["can"]
        a, b, c = rows[REMOTE + A_ID], rows[REMOTE + B_ID], rows[REMOTE + C_ID]
        assert a["status"] == "ok" and a["can"] == {"refresh": "", "check": "",
                                                    "approve": "not-auto", "install": ""}, a
        assert a["pinned"] == FP_A and not a["plain_http"] and a["caps"] == ["rollout"]
        assert b["plain_http"] and b["can"]["install"] == "monitor-only", b
        assert c["status"] == "unreachable" and c["can"]["check"] == "offline", c
        assert c["detail"] == "timed out" and c["version"] == "", c

    with fleet_of(node(A_ID, A_URL, fp=FP_A), node(B_ID, B_URL, plain=True, may=False),
                  node(C_ID, C_URL, fp=FP_B), available=False) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("the page's view: this node's command when it does not install by itself, a "
          "remote node's state, pin and what each action can do (monitor only, offline)  OK")


# ---------------------------------------------------------------------------- actions
def test_act_refused():
    async def go(st, f, net, clock):
        net.serve(A_URL)
        for kw, code, text in (
                ({"action": "reboot", "keys": [SELF_ID]}, "invalid", "is not one of"),
                ({"action": "install", "keys": [SELF_ID], "version": "latest"}, "invalid",
                 "is not a release"),
                ({"action": "check", "keys": ["", 5, None]}, "invalid", "choose one"),
                ({"action": "check", "keys": [SELF_ID, "fleet:nosuch", "x" * 100]},
                 "not-found", "not a node of this page: fleet:nosuch, " + "x" * 64)):
            try:
                await f.act(kw["action"], kw["keys"], version=kw.get("version", ""),
                            by="admin", ip="192.0.2.9")
            except FleetRefused as e:
                assert e.code == code and text in str(e), (code, str(e))
            else:
                raise AssertionError(kw)
        assert f.status() == {"state": "none"} and not f.running()
        net.gate = asyncio.Event()
        await f.act("check", [REMOTE + A_ID], by="admin", ip="192.0.2.9")
        assert f.running()
        try:
            await f.act("check", [SELF_ID], by="admin", ip="192.0.2.9")
        except FleetRefused as e:
            assert e.code == "busy", e
        else:
            raise AssertionError("a second action while one runs")
        for _ in range(1000):   # (its request under way, waiting for the node)
            if f.status()["nodes"][0]["state"] == "running":
                break
            await asyncio.sleep(0)
        # stop_task: the action ends there (cancelled), the pools are let go
        await f.stop_task()
        assert f._task.cancelled() and f._pool is None and f._history_pool is None
        assert f.status()["nodes"][0]["state"] == "running", "never finished"

    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
        assert audits(st, "fleet_check") == [], "a cancelled action is not audited"
    print("actions refused: an unknown action or release, no node, a node of no page, one "
          "under way (busy); stop_task cancels the one under way  OK")


def test_act_remote():
    async def go(st, f, net, clock):
        net.serve(A_URL)
        net.serve(B_URL, node_info=info(name="line-b"))
        ka, kb = REMOTE + A_ID, REMOTE + B_ID
        # check: what it found; one checked less than a minute ago
        net.answers[(A_URL, "POST", "/api/v1/updates")] = reply(
            200, {"state": "available", "latest": {"version": NEW}, "checked": True})
        s = await acted(f, "check", [ka, kb])
        assert results(s) == {ka: ("ok", f"found {NEW}"),
                              kb: ("skipped", WHY_TEXT["monitor-only"])}, s
        assert s["state"] == "done" and s["ended_at"] == clock.t and s["by"] == "admin"
        net.answers[(A_URL, "POST", "/api/v1/updates")] = reply(
            200, {"state": "current", "checked": False})
        s = await acted(f, "check", [ka])
        assert results(s)[ka] == ("ok", "current (checked less than a minute ago)"), s
        # its answers asked again by the page after an action
        assert A_ID not in f._seen
        # refusals: its error and detail, or the status; the request failing
        net.answers[(A_URL, "POST", "/api/v1/updates")] = reply(
            403, {"error": "forbidden", "detail": "a  monitor\ntoken"})
        assert results(await acted(f, "check", [ka]))[ka] == (
            "failed", "forbidden: a monitor token")
        net.answers[(A_URL, "POST", "/api/v1/updates")] = reply(500, "oops")
        assert results(await acted(f, "check", [ka]))[ka] == ("failed", "HTTP 500")
        net.answers[(A_URL, "POST", "/api/v1/updates")] = NodeError("tls-changed", "new cert")
        assert results(await acted(f, "check", [ka]))[ka] == ("failed", "tls-changed: new cert")
        # install: its own release, or the one asked for where it offers that one
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = reply(202, {})
        assert results(await acted(f, "install", [ka], force=True))[ka] == (
            "ok", f"installing {NEW}")
        assert net.calls[-1][4] == {"version": NEW, "force": True}
        n = len(net.calls)
        assert results(await acted(f, "install", [ka], version="9.9.8"))[ka] == (
            "skipped", f"its update check offers {NEW}, not 9.9.8")
        assert ("POST", "/api/v1/updates/install") not in net.paths(A_URL)[n:]
        net.serve(A_URL, node_updates=updates(state="current"))
        clock.t += FRESH_S   # (the page asks it again)
        assert results(await acted(f, "install", [ka], version=NEW))[ka] == (
            "skipped", f"its update check does not offer {NEW}")
        assert results(await acted(f, "install", [ka]))[ka] == (
            "skipped", WHY_TEXT["nothing"])
        # approve: in the mode auto, a release waiting for an approval
        net.serve(A_URL, node_updates=updates(mode="auto", auto="approval-needed"))
        clock.t += FRESH_S   # (the page asks it again)
        net.answers[(A_URL, "POST", "/api/v1/updates/approve")] = reply(200, {})
        assert results(await acted(f, "approve", [ka], version=NEW))[ka] == (
            "ok", f"{NEW} approved for its maintenance window")
        assert net.calls[-1][2:] == ("/api/v1/updates/approve", "s2n_token_x",
                                     {"version": NEW}), net.calls[-1]
        net.serve(A_URL, node_updates=updates(mode="off", state="off"))
        clock.t += FRESH_S   # (the page asks it again)
        assert results(await acted(f, "approve", [ka]))[ka] == ("skipped", WHY_TEXT["off"])
        # refresh: asked again; one that does not answer fails with why
        net.serve(A_URL)
        assert results(await acted(f, "refresh", [ka]))[ka] == ("ok", "")
        net.answers[(A_URL, "GET", "/api/v1/info")] = NodeError("unreachable", "timed out")
        assert results(await acted(f, "refresh", [ka]))[ka] == ("failed", "timed out")
        # a node removed while the action starts
        net.serve(A_URL)
        await f.survey(fresh=True)
        for action in ("refresh", "check"):
            await f.act(action, [ka], by="admin", ip="192.0.2.9")
            gone = f.node(A_ID)
            st.config.fleet.nodes.remove(gone)
            await f.wait()
            assert results(f.status())[ka] == ("skipped", "removed meanwhile"), f.status()
            st.config.fleet.nodes.append(gone)
            await f.survey(fresh=True)

    with fleet_of(node(A_ID, A_URL, fp=FP_A, name="line-a"),
                  node(B_ID, B_URL, plain=True, may=False, name="line-b")) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
        checks = audits(st, "fleet_check")
        assert checks and checks[0]["user"] == "admin" and checks[0]["ip"] == "192.0.2.9"
        assert checks[0]["detail"] == (f"line-a: ok, line-b: skipped "
                                       f"({WHY_TEXT['monitor-only']})"), checks[0]
        assert checks[-1]["detail"] == "line-a: skipped (removed meanwhile)", checks[-1]
        assert any(r["detail"].startswith(f"{NEW}: line-a: ok") for r in
                   audits(st, "fleet_approve")), audits(st, "fleet_approve")
        assert audits(st, "fleet_install") and not audits(st, "fleet_refresh")
        assert any("fleet: admin asks 2 node(s) to check" in ln for ln in st.lines)
        assert any(ln == "fleet: install on line-a (a.example:8443): ok: installing "
                   f"{NEW}" for ln in st.lines), [ln for ln in st.lines if "install" in ln]
        assert not any("refresh" in ln for ln in st.lines), "a refresh is not logged"
    print("actions on remote nodes: check (found, checked lately), refused / failed / "
          "unreachable, install (its release, another one skipped), approve, refresh, a "
          "node removed meanwhile; the audit and the log  OK")


def test_act_self():
    async def go(st, f, net, clock):
        me = SELF_ID
        upd = st.updates
        s = await acted(f, "check", [me])
        assert results(s)[me] == ("ok", f"found {NEW}"), s
        assert audits(st, "update_check")[-1]["detail"] == "available"
        upd.check = ({"state": "current", "latest": None}, False)
        n = len(audits(st, "update_check"))
        assert results(await acted(f, "check", [me]))[me] == (
            "ok", "current (checked less than a minute ago)")
        assert len(audits(st, "update_check")) == n, "not asked: no record"
        upd.refuse = RuntimeError("updates are off")
        assert results(await acted(f, "check", [me]))[me] == ("failed", "updates are off")
        upd.refuse = None
        assert results(await acted(f, "install", [me], force=True))[me] == (
            "ok", f"installing {NEW}: this node restarts")
        assert upd.calls[-1] == ("install", NEW, "admin (fleet updates)", True, "192.0.2.9")
        upd.refuse = InstallRefused("busy", "a session runs on COM3")
        assert results(await acted(f, "install", [me]))[me] == (
            "failed", "busy: a session runs on COM3")
        upd.refuse = None
        # approve: only with a release waiting for one
        assert results(await acted(f, "approve", [me]))[me] == (
            "skipped", WHY_TEXT["not-auto"])
        upd.mode = upd.settings.mode = "auto"
        assert results(await acted(f, "approve", [me]))[me] == ("skipped", WHY_TEXT["nothing"])
        upd.approval = True
        assert results(await acted(f, "approve", [me], version=NEW))[me] == (
            "ok", f"{NEW} approved for the maintenance window")
        assert upd.calls[-1] == ("approve", NEW, "admin", "192.0.2.9")
        # refresh: its check asked again
        assert results(await acted(f, "refresh", [me]))[me] == ("ok", "")
        assert upd.calls[-1] == ("refresh", True)
        # installed by hand: skipped, with the command to run
        upd.available = False
        s = await acted(f, "install", [me])
        state, detail = results(s)[me]
        assert state == "skipped" and detail.startswith(WHY_TEXT["by-hand"] + ": "), detail
        assert detail.endswith(" ser2netweb"), "its command"
        # off: everything but a refresh is skipped
        upd.mode = upd.settings.mode = "off"
        assert results(await acted(f, "check", [me]))[me] == ("skipped", WHY_TEXT["off"])

    with fleet_of() as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("actions on this node: check (found, asked lately, off), install (refused: its "
          "code), approve (not auto, nothing, approved), refresh, by hand with its command  OK")


def _peer(node_id, *, caps=("rollout", "fleet"), **u):
    upd = {"mode": "auto", "state": "available", "latest": NEW, "restarts": True,
           "peer_install": True, "peer_manage": True, "approval": True}
    upd.update(u)
    return {"id": node_id, "name": "peer-" + node_id[:2], "version": "3.6.0",
            "caps": list(caps), "updates": upd}


def test_act_peer():
    async def go(st, f, net, clock):
        cl = st.cluster
        cl.add("192.168.7.21", 8080, _peer("21" * 8))
        cl.add("192.168.7.22", 8080, _peer("22" * 8, caps=("rollout",)))      # (no "fleet")
        cl.add("192.168.7.23", 8080, _peer("23" * 8, peer_install=False, restarts=False))
        cl.add("192.168.7.24", 8080, None)                                     # (offline)
        cl.add("192.168.7.25", 8080, _peer("25" * 8, peer_install=False))
        p1, p2, p3, p5 = "21" * 8, "22" * 8, "23" * 8, "25" * 8
        a1 = "192.168.7.21:8080"
        rows = {r["key"]: r for r in await f.survey(fresh=True)}
        assert rows[p1]["kind"] == "peer" and rows[p1]["manage"] and rows[p1]["seen_at"] == \
            clock.t, rows[p1]
        off = next(r for r in rows.values() if r["addr"] == "192.168.7.24:8080")
        assert off["status"] == "unreachable" and off["key"] == "", off
        # check: what it found (signed), asked lately, no answer, refused
        cl.answer[(a1, "/api/cluster/update/check")] = {"ok": True, "latest": NEW,
                                                        "checked": True}
        s = await acted(f, "check", [p1, p2])
        assert results(s) == {p1: ("ok", f"found {NEW}"),
                              p2: ("skipped", WHY_TEXT["no-manage"])}, s
        assert cl.posts[-1] == (a1, "/api/cluster/update/check", {}, "admin", True)
        assert a1 in cl.forgot
        cl.answer[(a1, "/api/cluster/update/check")] = {"ok": True, "state": "current"}
        assert results(await acted(f, "check", [p1]))[p1] == (
            "ok", "current (checked less than a minute ago)")
        cl.answer[(a1, "/api/cluster/update/check")] = None
        assert results(await acted(f, "check", [p1]))[p1] == (
            "failed", "it did not answer (signed)")
        cl.answer[(a1, "/api/cluster/update/check")] = {"ok": False, "error": "off",
                                                        "detail": "updates are  off"}
        assert results(await acted(f, "check", [p1]))[p1] == ("failed", "off: updates are off")
        cl.answer[(a1, "/api/cluster/update/check")] = {"ok": False}
        assert results(await acted(f, "check", [p1]))[p1] == ("failed", "refused")
        # approve and install: their requests and fields
        cl.answer[(a1, "/api/cluster/update/approve")] = {"ok": True}
        assert results(await acted(f, "approve", [p1], version=NEW))[p1] == (
            "ok", f"{NEW} approved for its maintenance window")
        assert cl.posts[-1][1:3] == ("/api/cluster/update/approve",
                                     {"version": NEW, "approve": "1"}), cl.posts[-1]
        cl.answer[(a1, PEER_PATH)] = {"ok": True}
        s = await acted(f, "install", [p1, p3, p5], force=True)
        assert results(s) == {
            p1: ("ok", f"installing {NEW}"),
            p3: ("skipped", WHY_TEXT["by-hand"]),
            p5: ("skipped", WHY_TEXT["no-manage"])}, s
        assert cl.posts[-1][1:3] == (PEER_PATH, {"version": NEW, "rollout": s["id"],
                                                 "force": "1"}), cl.posts[-1]
        # refresh: asked again (forgotten first)
        assert results(await acted(f, "refresh", [p1]))[p1] == ("ok", "")
        cl.local[a1] = None
        assert results(await acted(f, "refresh", [p1]))[p1] == ("failed", "it does not answer")
        cl.local[a1] = _peer(p1)
        # a node that leaves the cluster while the action starts
        await f.survey()
        for action in ("refresh", "check"):
            await f.act(action, [p1], by="admin", ip="192.0.2.9")
            kept = cl.targets
            cl.targets = [t for t in kept if t["ip"] != "192.168.7.21"]
            await f.wait()
            assert results(f.status())[p1] == ("failed", "no longer a node of the cluster")
            cl.targets = kept

    with fleet_of(cluster=True) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("actions on cluster nodes: the signed check / approve / install and their answers "
          "(found, asked lately, none, refused), no fleet cap, by hand, refresh, a node that "
          "left the cluster  OK")


def test_same_node_twice_and_failures():
    async def go(st, f, net, clock):
        # a remote node that is this node (its id): asked once, as this node, which is last
        net.serve(A_URL, node_info=info(node_id=SELF_ID, name="me-again"))
        net.serve(C_URL, node_info=info(name="line-c"))
        rows = {r["key"]: r for r in await f.survey(fresh=True)}
        assert rows[REMOTE + A_ID]["same_as"] == "here" and rows[REMOTE + A_ID]["same_self"]
        net.answers[(C_URL, "POST", "/api/v1/updates")] = reply(200, {"state": "current"})
        s = await acted(f, "check", [SELF_ID, REMOTE + A_ID, REMOTE + C_ID, SELF_ID])
        assert [n["key"] for n in s["nodes"]] == [REMOTE + C_ID, SELF_ID, REMOTE + A_ID], s
        r = results(s)
        assert r[REMOTE + A_ID] == ("skipped", "the same node as here, which this action "
                                    "takes too"), r
        assert r[SELF_ID][0] == "ok" and r[REMOTE + C_ID][0] == "ok", r
        assert ("POST", "/api/v1/updates") not in net.paths(A_URL)
        # one node's bug fails its own result only
        net.answers[(C_URL, "POST", "/api/v1/updates")] = ValueError("a bug")
        s = await acted(f, "check", [REMOTE + C_ID, SELF_ID])
        assert results(s)[REMOTE + C_ID] == ("failed", "ValueError: a bug"), s
        assert results(s)[SELF_ID][0] == "ok" and s["state"] == "done"
        # the action's own end failing (its audit record): said, and it is done
        def broken(*_a, **_k):
            raise OSError("disk full")
        st.audit = broken
        await f.act("check", [SELF_ID], by="admin", ip="192.0.2.9")
        await f.wait()
        await asyncio.sleep(0)
        assert f.status()["state"] == "done" and f.status()["ended_at"] == clock.t
        assert any(ln == "WARNING: fleet: the action stopped: OSError: disk full"
                   for ln in st.lines), st.lines[-3:]

    with fleet_of(node(A_ID, A_URL, fp=FP_A), node(C_ID, C_URL, fp=FP_B)) as (
            st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("a remote node that is this node is asked once, as this node (last); one node's "
          "bug fails its result only; an action whose end fails is said and done  OK")


# ---------------------------------------------------------------------------- odd answers, races
def test_odd_answers():
    """One node's odd answer is that node's error: the others' rows are there."""
    async def go(st, f, net, clock):
        net.serve(C_URL, node_info=info(name="line-c"))
        for odd in (5, True, {"update-install": 1}, "update-install"):
            net.serve(A_URL, node_info={**info(), "features": odd})
            rows = {r["key"]: r for r in await f.survey(fresh=True)}
            assert rows[REMOTE + A_ID]["status"] == "ok", (odd, rows[REMOTE + A_ID])
            assert rows[REMOTE + A_ID]["caps"] == [], odd
            assert rows[REMOTE + C_ID]["status"] == "ok", odd
        # what nobody thought of: that node's status, said in the log
        net.answers[(A_URL, "GET", "/api/v1/info")] = ValueError("a bug")
        rows = {r["key"]: r for r in await f.survey(fresh=True)}
        a = rows[REMOTE + A_ID]
        assert (a["status"], a["detail"]) == ("error", "ValueError: a bug"), a
        assert rows[REMOTE + C_ID]["status"] == "ok"
        assert any("the answer of line-a (a.example:8443) could not be read" in ln
                   for ln in st.lines), st.lines[-3:]

    with fleet_of(node(A_ID, A_URL, fp=FP_A, name="line-a"),
                  node(C_ID, C_URL, fp=FP_B)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("a node's odd answer (features that is no list, anything else): its own row only  OK")


def test_ids_not_known():
    """A remote node that says no id is not the cluster node whose id is not known either."""
    async def go(st, f, net, clock):
        st.cluster.add("10.0.0.77", 8080, None)          # (never answered: no id)
        no_id = info()
        no_id.pop("id")
        net.serve(A_URL, node_info=no_id)
        rows = await f.survey(fresh=True)
        row = next(r for r in rows if r.get("remote"))
        assert row["online"] and "same_as" not in row, row
    with fleet_of(node(A_ID, A_URL, fp=FP_A), cluster=True) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("nodes whose ids are not known are not called the same  OK")


def test_long_checks():
    """A request that makes the node ask its sources gets the time a check takes."""
    async def go(st, f, net, clock):
        waits = []
        real = net.offload

        async def offload(fn, /, *args, **kw):
            if fn is fleetnet.call:
                waits.append((args[1], args[2], kw.pop("wait", None)))
            return await real(fn, *args, **kw)
        f.offload = offload
        net.serve(A_URL, node_updates=updates(latest="9.9.8"))
        net.answers[(A_URL, "POST", "/api/v1/updates")] = reply(200, {"state": "current"})
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = reply(202, {})
        await acted(f, "check", [REMOTE + A_ID])
        await f.ask_install(A_ID, NEW, force=False, by="x")
        checks = [w for m, p, w in waits if (m, p) == ("POST", "/api/v1/updates")]
        assert checks == [fleetnet.CHECK_S] * 2 and fleetnet.CHECK_S >= 60, waits
        assert all(w is None for m, _p, w in waits if m == "GET"), waits
    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("Check now and a rollout's check of a remote node wait as long as a check takes  OK")


async def _until(cond):
    for _ in range(1000):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("never came")


def test_two_actions_at_once():
    async def go(st, f, net, clock):
        for url in (A_URL, C_URL):
            net.serve(url)
            net.answers[(url, "POST", "/api/v1/updates/install")] = reply(202, {})
        net.gate = asyncio.Event()       # (the nodes take their time: both are still asked)
        alice = asyncio.ensure_future(f.act("install", [REMOTE + A_ID], by="alice", ip="x"))
        bob = asyncio.ensure_future(f.act("install", [REMOTE + C_ID], by="bob", ip="x"))
        await _until(lambda: len(f._looking) == 2)
        net.gate.set()
        first, second = await asyncio.gather(alice, bob, return_exceptions=True)
        assert isinstance(second, FleetRefused) and second.code == "busy", second
        assert first["by"] == "alice", first
        await f.wait()
        assert ("POST", "/api/v1/updates/install") in net.paths(A_URL), "never asked"
        assert ("POST", "/api/v1/updates/install") not in net.paths(C_URL)
        assert results(f.status()) == {REMOTE + A_ID: ("ok", f"installing {NEW}")}, f.status()
        assert [r["user"] for r in audits(st, "fleet_install")] == ["alice"]
        # one that was refused holds nothing up
        try:
            await f.act("check", ["fleet:nosuch"], by="bob", ip="x")
        except FleetRefused as e:
            assert e.code == "not-found", e
        else:
            raise AssertionError("f.act: not refused")
        assert not f.running()

    with fleet_of(node(A_ID, A_URL, fp=FP_A), node(C_ID, C_URL, fp=FP_B)) as (
            st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("two actions started at the same time: the first is done, the second is busy  OK")


def test_removed_during_survey():
    async def go(st, f, net, clock):
        net.serve(A_URL)
        net.serve(C_URL, node_info=info(name="line-c"))
        net.gate = asyncio.Event()
        survey = asyncio.ensure_future(f.survey(fresh=True))
        await _until(lambda: len(f._looking) == 2)
        await f.remove(A_ID, by="admin", ip="192.0.2.9")
        net.gate.set()
        rows = await survey
        assert [r["key"] for r in rows] == [SELF_ID, REMOTE + C_ID], rows
        await asyncio.sleep(0)
        assert A_ID not in f._seen, "a removed node's answer was kept"

    with fleet_of(node(A_ID, A_URL, fp=FP_A), node(C_ID, C_URL, fp=FP_B)) as (
            st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("a node removed while the nodes are asked: the others' rows, its answer not "
          "kept  OK")


def test_clock_set_back():
    async def go(st, f, net, clock):
        net.serve(A_URL)
        await f.look(f.node(A_ID))
        clock.t -= 3600
        n = len(net.calls)
        await f.look(f.node(A_ID), fresh=False)
        assert len(net.calls) == n + 2, "an answer from before the clock was set back"
        await f.look(f.node(A_ID), fresh=False)
        assert len(net.calls) == n + 2, "reused again from then on"

    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("the clock set back: a node is asked again, not shown as it was  OK")


def test_rollout_behind_proxy():
    """The proxy's Date header is `skew` seconds ahead of the node's own clock; the node's
    last installation before was of the same version (it failed)."""
    async def go(st, f, net, clock, skew, before):
        r = st.rollout
        r.clock = clock

        async def sleep(s):
            clock.t += s
        r.sleep = sleep
        asked = []

        def done():
            return bool(asked) and clock.t >= asked[0] + 40

        def install(_body):
            asked.append(clock.t)
            return reply(202, {}, date=clock.t)

        def its_updates(_body):
            u = updates(state="current" if done() else "available")
            if done():
                u["install"]["last"] = {"version": NEW, "state": "installed",
                                        "at": asked[0] + 40 - skew}
            elif before is not None:
                u["install"]["last"] = {"version": NEW, "state": "failed",
                                        "at": clock.t0 + before}
            return reply(200, u)
        clock.t0 = clock.t
        net.answers[(A_URL, "GET", "/api/v1/info")] = lambda _b: reply(
            200, info(version=NEW if done() else "3.11.0"))
        net.answers[(A_URL, "GET", "/api/v1/updates")] = its_updates
        net.answers[(A_URL, "POST", "/api/v1/updates/install")] = install
        await r.start(NEW, [REMOTE + A_ID], by="admin", ip="192.0.2.9")
        await r._task
        s = r.status()
        n = s["nodes"][0]
        assert (s["state"], n["state"]) == ("done", "installed"), (skew, before, n)
        assert n["asked_at"] == asked[0], n
        assert clock.t - clock.t0 < 600, (skew, clock.t - clock.t0)

    # (before: seconds from the request to the old entry, by the proxy's clock)
    for skew, before in ((0, None), (120, None), (120, -3600), (-120, 60)):
        with fleet_of(node(A_ID, A_URL, fp=FP_A, name="line-a")) as (st, f, net, clock):
            asyncio.run(go(st, f, net, clock, skew, before))
    print("a rollout to a node behind a proxy with another clock: its new installation "
          "counts, the one before does not  OK")


def test_not_saved():
    """config.json can't be written: said as such, and the nodes are as they were."""
    async def go(st, f, net, clock):
        net.certs[A_URL] = (FP_B, False)
        net.certs[C_URL] = (FP_B, False)
        net.serve(C_URL)
        kept = st.store.save

        def full(*_a, **_k):
            raise OSError(28, "No space left on device")
        st.store.save = full
        try:
            for what, call in (
                    ("remove", lambda: f.remove(A_ID, by="admin", ip="x")),
                    ("confirm", lambda: f.confirm(A_ID, FP_B, by="admin", ip="x")),
                    ("add", lambda: f.add(name="c", url=C_URL, token="t", may_install=True,
                                          plain_http_trusted=False, tls_sha256=FP_B,
                                          by="admin", ip="x"))):
                try:
                    await call()
                except FleetRefused as e:
                    assert e.code == "save-failed", (what, e.code, str(e))
                    assert "No space left" in str(e), (what, str(e))
                else:
                    raise AssertionError(what)
        finally:
            st.store.save = kept
        assert [(n.id, n.tls_sha256) for n in f.nodes] == [(A_ID, FP_A)], f.nodes

    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("config.json can't be written: save-failed, not not-found; the nodes as they "
          "were  OK")


# ---------------------------------------------------------------------------- probe, enrol
def test_probe():
    async def go(st, f, net, clock):
        for url, trusted, code in (("ftp://x", True, "invalid"), ("", True, "invalid"),
                                   ("https://192.168.1..5:8443", False, "invalid"),
                                   ("https://" + "x" * 64 + ".example", False, "invalid"),
                                   ("http://10.0.0.9:8080/ağ", True, "invalid"),
                                   ("http://10.0.0.9:8080", False, "plain-http")):
            try:
                await f.probe(url, plain_http_trusted=trusted)
            except FleetRefused as e:
                assert e.code == code, (url, e.code)
            else:
                raise AssertionError(url)
        url = "HTTPS://New.Example:8443/"
        net.certs["https://new.example:8443"] = NodeError("unreachable", "connection refused")
        try:
            await f.probe(url, plain_http_trusted=False)
        except FleetRefused as e:
            assert (e.code, str(e)) == ("unreachable", "connection refused"), e
        else:
            raise AssertionError("f.probe: not refused")
        net.certs["https://new.example:8443"] = (FP_B, True)
        net.answers[("https://new.example:8443", "GET", fleetnet.HEALTH_PATH)] = reply(
            200, {"status": "ok"})
        try:
            await f.probe(url, plain_http_trusted=False)
        except FleetRefused as e:
            assert e.code == "not-ser2netweb" and e.fingerprint == FP_B and e.ca_valid, e
            assert "GET /api/v1/health: 200" in str(e), e
        else:
            raise AssertionError("f.probe: not refused")
        net.answers[("https://new.example:8443", "GET", fleetnet.HEALTH_PATH)] = reply(
            200, {"status": "ok", "mappings": 3})
        got = await f.probe(url, plain_http_trusted=False)
        assert got == {"url": "https://new.example:8443", "https": True, "fingerprint": FP_B,
                       "ca_valid": True, "health": {"status": "ok", "mappings": 3}}, got
        assert net.calls[-1][3] is None, "no token sent by a probe"
        # plain HTTP with the tick: no certificate
        net.answers[(B_URL, "GET", fleetnet.HEALTH_PATH)] = reply(200, {"status": "ok",
                                                                         "mappings": 0})
        got = await f.probe(B_URL, plain_http_trusted=True)
        assert got["https"] is False and got["fingerprint"] == "", got

    with fleet_of() as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("the probe of an address: refused (not an address, plain HTTP without the tick, "
          "unreachable, not ser2netweb with its certificate), what it answers  OK")


def test_enroll():
    url = "https://n.example:8443"
    path = (url, "POST", "/api/v1/fleet/enroll")

    async def enroll(f, scopes, **kw):
        return await f.enroll_scopes(url=kw.get("url", url), tls_sha256=FP_A,
                                     plain_http_trusted=False, user="admin",
                                     password="s3cret!", totp=kw.get("totp", ""),
                                     scopes=scopes, label="fleet-here-abc123")

    async def go(st, f, net, clock):
        async def refused(scopes, code, **kw):
            try:
                await enroll(f, scopes, **kw)
            except FleetRefused as e:
                assert e.code == code, (e.code, str(e))
                return e
            raise AssertionError(code)

        await refused(["fleet-update"], "https-only", url="http://n.example:8080")
        assert net.calls == [], "nothing sent over plain HTTP"
        await refused(["bootenv"], "invalid")
        await refused([], "invalid")
        # one scope: "scope" (3.5.0); with the two-factor code
        net.answers[path] = reply(201, {"token": "s2n_made", "scope": "fleet-update"})
        assert await enroll(f, ["fleet-update"], totp="123456") == ("s2n_made",
                                                                   ["fleet-update"])
        assert net.calls[-1][4] == {"user": "admin", "password": "s3cret!",
                                    "label": "fleet-here-abc123", "totp": "123456",
                                    "scope": "fleet-update"}, net.calls[-1][4]
        assert net.bodies[-1] == {}, "the credentials are not kept once sent"
        # several: "scopes" (3.6.0), the scopes it got
        net.answers[path] = reply(201, {"token": "s2n_made2",
                                        "scopes": ["fleet-monitor", "history-read", 3]})
        assert await enroll(f, ["history-read", "fleet-monitor"]) == (
            "s2n_made2", ["fleet-monitor", "history-read"])
        assert net.calls[-1][4]["scopes"] == ["fleet-monitor", "history-read"]
        assert "scope" not in net.calls[-1][4] and "totp" not in net.calls[-1][4]
        # a node before 3.6.0: a 400 that does not name "scopes": asked again for the fleet
        # scope alone; one without a fleet scope among them: refused
        def older(body):
            if "scopes" in body:
                return reply(400, {"error": "invalid_request", "detail": "user, password, "
                                   "scope (one of fleet-monitor, fleet-update) are needed"})
            return reply(201, {"token": "s2n_old"})
        net.answers[path] = older
        n = len(net.calls)
        assert await enroll(f, ["fleet-update", "history-read"]) == ("s2n_old",
                                                                     ["fleet-update"])
        assert [c[4].get("scope") for c in net.calls[n:]] == [None, "fleet-update"]
        assert all(b == {} for b in net.bodies[n:]), "both bodies cleared"
        await refused(["history-read", "bootenv-apply"], "old-scopes")
        # the node's refusals
        for status, code in ((404, "old"), (401, "credentials"), (429, "too-many"),
                             (403, "forbidden"), (500, "invalid")):
            net.answers[path] = reply(status, {"detail": f"said {status}"})
            e = await refused(["fleet-monitor"], code)
            if status != 404:
                assert str(e) == f"said {status}", e
        net.answers[path] = reply(201, {"token": 5})
        assert str(await refused(["fleet-monitor"], "invalid")) == "HTTP 201"
        # the connection: a changed certificate (its fingerprint), unreachable
        net.answers[path] = NodeError("tls-unconfirmed", "not confirmed", fingerprint=FP_B)
        e = await refused(["fleet-monitor"], "tls-mismatch")
        assert e.fingerprint == FP_B
        assert net.bodies[-1] == {}, "cleared when the request failed too"
        net.answers[path] = NodeError("unreachable", "timed out")
        assert str(await refused(["fleet-monitor"], "unreachable")) == "timed out"
        # enroll(): the token alone
        net.answers[path] = reply(201, {"token": "s2n_one"})
        assert await f.enroll(url=url, tls_sha256=FP_A, plain_http_trusted=False,
                              user="admin", password="pw", totp="", scope="fleet-monitor",
                              label="x") == "s2n_one"
        assert net.calls[-1][4]["scope"] == "fleet-monitor"

    with fleet_of() as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("the enrolment: https only, its scopes (scope / scopes; an older node asked "
          "again for its fleet scope, or refused), each refusal of the node, the "
          "credentials cleared once sent  OK")


# ---------------------------------------------------------------------------- add, remove, confirm
def test_add():
    async def go(st, f, net, clock):
        async def refused(code, **kw):
            args = {"name": "", "url": C_URL, "token": "s2n_tok", "may_install": True,
                    "plain_http_trusted": False, "tls_sha256": "", "by": "admin",
                    "ip": "192.0.2.9"}
            args.update(kw)
            try:
                await f.add(**args)
            except FleetRefused as e:
                assert e.code == code, (code, e.code, str(e))
                return e
            raise AssertionError(code)

        await refused("invalid", url="ftp://x")
        for bad in ("", "has space", "x" * 513, "tab\there", "é"):
            await refused("invalid", token=bad)
        await refused("exists", url=A_URL + "/")
        await refused("invalid", tls_sha256="abc")
        await refused("plain-http", url="http://10.0.0.3:8080")
        net.certs[C_URL] = NodeError("unreachable", "connection refused")
        await refused("unreachable")
        net.certs[C_URL] = (FP_B, False)
        e = await refused("tls-mismatch", tls_sha256=FP_A)
        assert (e.fingerprint, e.ca_valid) == (FP_B, False)
        e = await refused("tls-unconfirmed")
        assert e.fingerprint == FP_B
        # the token or the node refused: nothing kept
        net.answers[(C_URL, "GET", "/api/v1/info")] = reply(403, {}, fp=FP_B)
        await refused("token-refused", tls_sha256=FP_B)
        net.answers[(C_URL, "GET", "/api/v1/info")] = NodeError("tls-changed", "x",
                                                                fingerprint="cc" * 32)
        assert (await refused("tls-mismatch", tls_sha256=FP_B)).fingerprint == "cc" * 32
        net.serve(C_URL)
        net.answers[(C_URL, "GET", "/api/v1/updates")] = reply(503, {})
        await refused("unreachable", tls_sha256=FP_B)
        assert [n.url for n in f.nodes] == [A_URL] and set(f._seen) <= {A_ID}
        # full
        kept = list(st.config.fleet.nodes)
        st.config.fleet.nodes += [FleetNode(id=f"{i:016x}", name=f"n{i}",
                                            url=f"https://h{i}.example", token="t")
                                  for i in range(FLEET_NODES_MAX - 1)]
        await refused("full")
        st.config.fleet.nodes[:] = kept
        # a certificate a trusted CA issued for the name: no fingerprint needed, it is pinned
        net.certs[C_URL] = (FP_B, True)
        net.serve(C_URL, node_info=info(name="line-c", scopes=("fleet-monitor",
                                                               "history-read")))
        added = await f.add(name="", url=C_URL, token="s2n_tok", may_install=False,
                            plain_http_trusted=True, tls_sha256="", by="admin",
                            ip="192.0.2.9")
        assert (added.name, added.tls_sha256, added.plain_http_trusted, added.may_install) == (
            "line-c", FP_B, False, False), added
        assert [n["url"] for n in saved_nodes(st)] == [A_URL, C_URL]
        assert C_URL in f.known_urls()
        rec = audits(st, "fleet_node_add")[-1]
        assert rec["detail"] == (f"line-c {C_URL} (monitor only; token: fleet-monitor,"
                                 f"history-read; certificate {FP_B[:16]}…)"), rec
        assert any(f"added the remote node line-c ({C_URL}, monitor only)" in ln
                   for ln in st.lines)
        # plain HTTP on a trusted network; no name, none said: its address
        url = "http://10.0.0.7:8080"
        net.serve(url, node_info={**info(caller=False), "name": ""}, rollout=403)
        added = await f.add(name="  ", url=url, token="s2n_tok", may_install=True,
                            plain_http_trusted=True, tls_sha256="", by="admin",
                            ip="192.0.2.9")
        assert (added.name, added.tls_sha256, added.plain_http_trusted) == (
            "10.0.0.7:8080", "", True), added
        rec = audits(st, "fleet_node_add")[-1]
        assert rec["detail"].endswith("(may install; token: viewer; plain HTTP)"), rec
        # two adds of one address at the same time: one is added
        url = "https://d.example:8443"
        net.certs[url] = (FP_A, False)
        net.serve(url)
        got = await asyncio.gather(*[f.add(name=f"d{i}", url=url, token="s2n_tok",
                                           may_install=True, plain_http_trusted=False,
                                           tls_sha256=FP_A, by="admin", ip="192.0.2.9")
                                     for i in range(2)], return_exceptions=True)
        ok = [g for g in got if isinstance(g, FleetNode)]
        bad = [g for g in got if isinstance(g, FleetRefused)]
        assert len(ok) == 1 and len(bad) == 1 and bad[0].code == "invalid", got
        assert "is a remote node already" in str(bad[0])
        assert [n.url for n in f.nodes].count(url) == 1 and ok[0].id in f._seen
        assert [n["url"] for n in saved_nodes(st)].count(url) == 1

    with fleet_of(node(A_ID, A_URL, fp=FP_A)) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("adding a node: every refusal (address, token, there already, full, fingerprint, "
          "plain HTTP, certificate, token, not ser2netweb); a CA's certificate pinned; "
          "plain HTTP; its name; two adds of one address at once; config.json and the "
          "audit  OK")


def test_remove_and_confirm():
    async def go(st, f, net, clock):
        async def refused(fn, code, *args):
            try:
                await fn(*args, by="admin", ip="192.0.2.9")
            except FleetRefused as e:
                assert e.code == code, (code, e.code, str(e))
                return e
            raise AssertionError(code)

        await refused(f.remove, "not-found", "f" * 16)
        await refused(f.confirm, "not-found", "f" * 16, FP_B)
        await refused(f.confirm, "invalid", B_ID, FP_B)          # (an http:// node)
        await refused(f.confirm, "invalid", A_ID, "zz")
        net.certs[A_URL] = NodeError("unreachable", "timed out")
        assert str(await refused(f.confirm, "unreachable", A_ID, FP_B)) == "timed out"
        net.certs[A_URL] = (FP_B, False)
        e = await refused(f.confirm, "tls-mismatch", A_ID, "cc" * 32)
        assert e.fingerprint == FP_B
        # confirmed (written with colons, in capitals): pinned, saved, audited
        f._seen[A_ID] = {"at": 0}
        shown = ":".join(FP_B[i:i + 2] for i in range(0, 64, 2)).upper()
        assert (await f.confirm(A_ID, shown, by="admin", ip="192.0.2.9")).tls_sha256 == FP_B
        assert A_ID not in f._seen
        assert [n["tls_sha256"] for n in saved_nodes(st) if n["id"] == A_ID] == [FP_B]
        rec = audits(st, "fleet_node_certificate")[-1]
        assert rec["detail"] == f"a {A_URL}: {FP_B[:16]}… (was {FP_A[:16]}…)", rec
        # removed while its certificate was asked for
        def gone_meanwhile(url):
            st.config.fleet.nodes[:] = [n for n in st.config.fleet.nodes if n.url != url]
            return ("cc" * 32, False)
        net.certs[A_URL] = None
        kept = net.offload

        async def offload(fn, /, *args, **kw):
            if fn is fleetnet.certificate:
                return gone_meanwhile(args[0])
            return await kept(fn, *args, **kw)
        f.offload = offload
        await refused(f.confirm, "not-found", A_ID, "cc" * 32)
        f.offload = kept
        # removed: its answers forgotten, saved, audited
        f._seen[B_ID] = {"at": 0}
        assert (await f.remove(B_ID, by="admin", ip="192.0.2.9")).id == B_ID
        assert B_ID not in f._seen and saved_nodes(st) == []
        assert audits(st, "fleet_node_remove")[-1]["detail"] == f"b {B_URL}"

    with fleet_of(node(A_ID, A_URL, fp=FP_A, name="a"),
                  node(B_ID, B_URL, plain=True, name="b")) as (st, f, net, clock):
        asyncio.run(go(st, f, net, clock))
    print("removing a node and confirming its certificate: not found, not https, a "
          "fingerprint that is none, unreachable, another certificate now, removed "
          "meanwhile; pinned and saved, the audit  OK")


# ---------------------------------------------------------------------------- the scan
class _Health(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"status": "ok", "mappings": 2}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_scan():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async def finished(f):
        await asyncio.wait_for(asyncio.shield(f._scan_task), 30)
        return f.scan_status()

    async def go(st, f, net, clock):
        assert f.scan_status() == {"state": "none"}
        for cidr, ports in (("8.8.8.0/24", [8080]), ("10.0.0.0/16", [8080]),
                            ("10.0.0.0/24", []), ("nonsense", [80])):
            try:
                await f.scan_start(cidr, ports, by="admin", ip="192.0.2.9")
            except FleetRefused as e:
                assert e.code == "scan", e
            else:
                raise AssertionError(cidr)
        st.cluster.own = ("127.0.0.1", port, "http")       # (this node's own address)
        s = await f.scan_start(" 127.0.0.1/32 ", [port, port], by="admin", ip="192.0.2.9")
        assert (s["state"], s["cidr"], s["ports"], s["total"]) == (
            "running", "127.0.0.1/32", [port], 1), s
        try:
            await f.scan_start("127.0.0.1/32", [port], by="admin", ip="192.0.2.9")
        except FleetRefused as e:
            assert e.code == "busy"
        else:
            raise AssertionError("a second scan while one runs")
        s = await finished(f)
        url = f"http://127.0.0.1:{port}"
        assert s["state"] == "done" and s["done"] == 1 and s["ended_at"] == clock.t, s
        assert [(x["url"], x["self"], x["known"], x["mappings"]) for x in s["found"]] == [
            (url, True, False, 2)], s
        assert any(f"the scan of 127.0.0.1/32 found 1 ser2netweb node(s): {url}" in ln
                   for ln in st.lines)
        assert audits(st, "fleet_scan")[-1]["detail"] == f"127.0.0.1/32 ports {port} (1 probes)"
        # known: a node of the page now
        st.config.fleet.nodes.append(FleetNode(id=C_ID, name="c", url=url, token="t",
                                               plain_http_trusted=True))
        assert f.scan_status()["found"][0]["known"] is True
        # a scan that fails is done, with nothing found and a warning
        kept = fleetnet.scan

        async def broken(*_a, **_k):
            raise RuntimeError("no sockets")
        fleetnet.scan = broken
        try:
            st.cluster.own = ("fd00::1", 8443, "https")
            await f.scan_start("127.0.0.1/32", [port], by="admin", ip="192.0.2.9")
            s = await finished(f)
        finally:
            fleetnet.scan = kept
        assert s["state"] == "done" and s["found"] == [], s
        assert "WARNING: fleet: the scan stopped: RuntimeError: no sockets" in st.lines
        assert f._own_url() == "https://[fd00::1]:8443"
        # a scan under way ends with stop_task
        gate = asyncio.Event()

        async def slow(*_a, **_k):
            await gate.wait()
        fleetnet.scan = slow
        try:
            await f.scan_start("127.0.0.1/32", [port], by="admin", ip="192.0.2.9")
            await asyncio.sleep(0)
            await f.stop_task()
        finally:
            fleetnet.scan = kept
        assert f._scan_task.cancelled() and f.scan_status()["state"] == "running"

    try:
        with fleet_of() as (st, f, net, clock):
            asyncio.run(go(st, f, net, clock))
    finally:
        srv.shutdown()
        srv.server_close()
    print("the scan: ranges and ports refused, a real scan of 127.0.0.1 (this node's own "
          "address marked, known once added), busy while one runs, one that fails, one "
          "ended by stop_task; the log and the audit  OK")


def main():
    test_look()
    test_token_power()
    test_rollout_requests()
    test_view()
    test_act_refused()
    test_act_remote()
    test_act_self()
    test_act_peer()
    test_same_node_twice_and_failures()
    test_odd_answers()
    test_ids_not_known()
    test_long_checks()
    test_two_actions_at_once()
    test_removed_during_survey()
    test_clock_set_back()
    test_rollout_behind_proxy()
    test_not_saved()
    test_probe()
    test_enroll()
    test_add()
    test_remove_and_confirm()
    test_scan()
    print("\nPASS: the Fleet updates page's logic against stand-in nodes")


if __name__ == "__main__":
    main()
