"""The Fleet updates page's routes and REST API (ser2netweb/web/routes/fleet.py) in this
process (tests/_asgi.py), with the fleet's and the rollout's work replaced by recorders: what
each route asks of them, and what it answers for each of their refusals.

  * who: an open-access visitor (even with the role admin) and an operator get 403 from
    every route, a GET that asks the nodes needs the X-CSRF-Token header; the REST API
    takes an admin's token only (a viewer's gets 403);
  * the results panel (the poll that sees the end has the table asked again); "Add a
    node…" step 1 (the address given, a refusal, what it answers) and a step 2 whose
    fingerprint was not ticked or is another one (nothing added);
  * the page's buttons (POST /api/fleet/action): an unknown action, no node ticked, a
    rollout's batch, release and refusal (each node's reason in the page's language), a
    rollout started (its panel), an action refused (busy) or started;
  * "Add a node…" step 2: a token made on the node with History: read too (a node before
    3.6.0 makes it without: a note), the enrolment refused (logged), the node refused after
    the token was made (the new fingerprint shown, the token to revoke: logged and audited,
    fleet_node_add_failed), a token over plain HTTP refused; removing a node, confirming its
    certificate (their refusals: 404 / 409);
  * the scan form: ports that are no numbers, a scan under way, a scan started; the range it
    offers (the /24 of this node's private address only);
  * the REST API: GET / POST / DELETE /api/v1/fleet/nodes, the certificate, the actions -
    every malformed body (400), each refusal's status (400, 404, 409, 502) with the
    fingerprint when there is one, a rollout (202, its refusal with the nodes);
  * the enrolment (POST /api/v1/fleet/enroll): a node with no password yet (503), a body
    over its limit (413), too many sign-ins at once (429), no room for another token (409);
  * a JSON body with an unpaired surrogate escape: 400;
  * the texts: a token's scopes, a full admin token, a viewer's.

Run: python3 tests/updates/test_fleet_routes.py
"""
import html
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from ser2netweb import i18n
from ser2netweb.config import API_TOKENS_MAX, FLEET_NODES_MAX, ApiToken, FleetNode
from ser2netweb.state import LOG_STDOUT_ENV
from ser2netweb.updates import fleetnet
from ser2netweb.updates.fleet import FleetRefused
from ser2netweb.updates.rollout import REMOTE, WHY_NOT, RolloutRefused
from ser2netweb.web import auth
from ser2netweb.web.routes import fleet as routes

os.environ.setdefault(LOG_STDOUT_ENV, "off")
PW = "fleet-routes-pass-1"
CSRF = "fleet-routes-csrf"
ADMIN, VIEWER = "s2n_admin_token_fleet_routes", "s2n_viewer_token_fleet_routes"
NODE_ID = "a000000000000001"
FP = "ab" * 32
NEW = "9.9.9"


HASH = auth.hash_password(PW)   # (once: hashing is slow on purpose)


def config(**more):
    return {"instance_id": "5e1f000000000002", "admin_ui": {"node_name": "here"},
            "users": [{"username": "admin", "password_hash": HASH, "role": "admin",
                       "pwd_version": 1},
                      {"username": "op", "password_hash": HASH, "role": "operator",
                       "pwd_version": 1}],
            "api_token_hash": auth.hash_token(ADMIN), "api_token_role": "admin",
            "api_tokens": [{"id": "00000000000000b1", "name": "viewer",
                            "sha256": auth.hash_token(VIEWER), "role": "viewer",
                            "created": 1700000000, "expires": 0}],
            **more}


def sign_in(a, user="admin"):
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW,
                                                 "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}",
            "X-CSRF-Token": CSRF}


def page(a, session, method, path, fields=None):
    st, h, body = a.call(method, path, fields=fields, headers=session)
    return st, h, html.unescape(body)


def api(a, method, path, body=None, token=ADMIN, raw=None):
    hdrs = {"Authorization": f"Bearer {token}"}
    if raw is not None:
        hdrs["Content-Type"] = "application/json"
    st, _h, text = a.call(method, path, json_body=body, headers=hdrs, raw_body=raw)
    try:
        return st, json.loads(text)
    except ValueError:
        return st, text


class Calls:
    """Replaces methods of an object with recorders: each call kept (name, kwargs), its
    answer the next of what the test set (an exception is raised)."""

    def __init__(self):
        self.calls = []
        self.answers = {}

    def on(self, obj, name, *answers):
        self.answers[name] = list(answers)

        async def fn(*args, **kw):
            self.calls.append((name, args, kw))
            got = self.answers[name].pop(0) if len(self.answers[name]) > 1 \
                else self.answers[name][0]
            if isinstance(got, BaseException):
                raise got
            return got
        setattr(obj, name, fn)

    def last(self, name):
        return next(c for c in reversed(self.calls) if c[0] == name)


def remote_row(**kw):
    row = {"key": REMOTE + NODE_ID, "id": REMOTE + NODE_ID, "remote": NODE_ID,
           "name": "line-7", "addr": "10.0.0.7:8443", "url": "https://10.0.0.7:8443",
           "kind": "remote", "self": False, "online": True, "status": "ok",
           "version": "3.6.0", "updates": {"mode": "notify", "how": {"kind": "x"}},
           "token": {"role": "operator", "scopes": ["fleet-update"], "secret": "no"},
           "tls": "pinned", "fingerprint": FP, "pinned": FP, "plain_http": False,
           "instance": "77" * 8, "can": {"check": ""}}
    row.update(kw)
    return row


# ---------------------------------------------------------------------------- texts
def test_texts():
    assert routes.scope_text(None) == "" and routes.scope_text({}) == ""
    assert routes.scope_text({"full": True}).startswith("a full admin token")
    assert routes.scope_text({"role": "operator"}) == "an operator token: monitor only"
    assert routes.scope_text({"role": ""}) == "a viewer token: monitor only"
    assert routes.scope_text({"scope": "fleet-update"}) == routes.scope_text(
        {"scopes": ["fleet-update"]}) != ""

    def at(ip):
        return types.SimpleNamespace(cluster=types.SimpleNamespace(
            advertised=lambda: (ip, 8080, "http")))
    assert routes.default_range(at("192.168.5.77")) == "192.168.5.0/24"
    for ip in ("8.8.8.8", "127.0.0.1", "0.0.0.0", "fd00::1", "not-an-address", ""):
        assert routes.default_range(at(ip)) == "", ip
    view = routes.node_view(remote_row(same_as="here"))
    assert view["token"] == {"role": "operator", "scope": "", "scopes": ["fleet-update"],
                             "history": False, "full": False}, view["token"]
    assert "how" not in view["updates"] and view["same_as"] == "here" and view["pinned"] == FP
    assert view["id"] == "77" * 8
    assert "token" not in routes.node_view({"kind": "self", "id": "x"}), "only a remote's"
    assert routes._code(WHY_NOT["offline"]) == "offline" and routes._code("odd") == "odd"
    assert routes._name([remote_row()], REMOTE + NODE_ID) == "line-7"
    assert routes._name([], "fleet:x") == "fleet:x"
    print("texts: a token's scopes, a full admin token, a viewer's; the scan's range (a "
          "private IPv4 /24 only); a node as the REST API shows it (no token)  OK")


# ---------------------------------------------------------------------------- the page
def test_page_access():
    with App(config(admin_ui={"node_name": "here", "require_login": False,
                              "anonymous_role": "admin"})) as a:
        st, _h, body = a.call("GET", "/fleet")
        assert st == 403 and "Sign in to manage other nodes." in body, (st, body[:200])
        op = sign_in(a, "op")
        for method, path in (("GET", "/fleet"), ("GET", "/api/fleet/table"),
                             ("GET", "/api/fleet/results"), ("GET", "/api/fleet/add-form"),
                             ("GET", "/api/fleet/scan-form"), ("GET", "/api/fleet/scan"),
                             ("POST", "/api/fleet/action"), ("POST", "/api/fleet/add"),
                             ("POST", "/api/fleet/remove"), ("POST", "/api/fleet/confirm"),
                             ("POST", "/api/fleet/scan")):
            st, _h, _b = page(a, op, method, path, {} if method == "POST" else None)
            assert st == 403, (method, path, st)
        admin = sign_in(a)
        assert page(a, admin, "GET", "/fleet")[0] == 200
        # a GET that asks the nodes needs the X-CSRF-Token header (a link from another
        # site has none)
        no_header = {"Cookie": admin["Cookie"]}
        for path in ("/api/fleet/table", "/api/fleet/results", "/api/fleet/add-form",
                     "/api/fleet/scan-form", "/api/fleet/scan"):
            assert a.call("GET", path, headers=no_header)[0] == 403, path
        # the results: the poll that sees the end has the table asked again
        rec = Calls()
        done = {"id": "1", "action": "check", "version": "", "force": False, "by": "admin",
                "started_at": 1.0, "ended_at": 2.0, "state": "done",
                "nodes": [{"key": REMOTE + NODE_ID, "name": "line-7", "addr": "10.0.0.7:8443",
                           "state": "failed", "detail": "it does not answer"}]}
        a.state.fleet.status = lambda: done
        st, h, body = page(a, admin, "GET", "/api/fleet/results?running=1")
        assert st == 200 and header(h, "hx-trigger") == "refreshFleet", (st, h)
        assert "line-7" in body and "it does not answer" in body, body
        st, h, _b = page(a, admin, "GET", "/api/fleet/results")
        assert st == 200 and header(h, "hx-trigger") is None
        # "Add a node…": its address (given by the scan's result), then what it answers
        st, _h, body = page(a, admin, "GET", "/api/fleet/add-form?url=https://10.0.0.7:8443"
                            "&name=line-7")
        assert st == 200 and 'value="https://10.0.0.7:8443"' in body and 'value="line-7"' in \
            body, body
        rec.on(a.state.fleet, "probe", FleetRefused("plain-http", "http needs the tick"))
        st, _h, body = page(a, admin, "POST", "/api/fleet/add", {"url": "http://10.0.0.7"})
        assert st == 400 and "“I trust this network”" in body, body
        rec.on(a.state.fleet, "probe", {"url": "https://10.0.0.7:8443", "https": True,
                                        "fingerprint": FP, "ca_valid": True})
        st, _h, body = page(a, admin, "POST", "/api/fleet/add", {
            "url": " https://10.0.0.7:8443/ ", "may_install": "1"})
        assert st == 200 and f'name="tls_sha256" value="{FP}"' in body, body
        assert rec.last("probe")[1:] == (("https://10.0.0.7:8443/",),
                                         {"plain_http_trusted": False})
        # step 2 without the fingerprint ticked, or with another one: not added
        for more in ({}, {"confirm": "1", "tls_sha256": "cd" * 32}):
            st, _h, body = page(a, admin, "POST", "/api/fleet/add", {
                "step": "2", "url": "https://10.0.0.7:8443", "token": "s2n_t", **more})
            assert st == 400 and "Tick that the fingerprint is the node’s" in body, body
        assert [c[0] for c in rec.calls] == ["probe"] * 4, rec.calls
    print("the page: an open-access visitor (role admin) and an operator get 403 from every "
          "route; a GET that asks the nodes needs its header; the results (the poll that "
          "sees the end); the add form's first step and an unconfirmed fingerprint  OK")


def test_actions():
    with App(config()) as a:
        s = sign_in(a)
        rec = Calls()
        fleet, rollout = a.state.fleet, a.state.rollout
        rows = [remote_row(), remote_row(key="fleet:b000000000000002", name="line-8")]
        rec.on(fleet, "survey", rows)
        st, _h, body = page(a, s, "POST", "/api/fleet/action", {"action": "reboot",
                                                                "node": SELF_KEY(a)})
        assert st == 400 and "Unknown action" in body, body
        st, _h, body = page(a, s, "POST", "/api/fleet/action", {"action": "check"})
        assert st == 400 and "Tick one or more nodes first." in body, body
        # a rollout: its batch and release, its refusal, started
        for fields in ({"batch": "x", "version": NEW}, {"batch": "0", "version": NEW},
                       {"batch": "99", "version": NEW}, {"batch": "1"}):
            st, _h, body = page(a, s, "POST", "/api/fleet/action", {
                "action": "rollout", "node": REMOTE + NODE_ID, **fields})
            assert st == 400 and "Choose the release to roll out" in body, (fields, body)
        rec.on(rollout, "start", RolloutRefused("not-eligible", "not every node can", {
            REMOTE + NODE_ID: WHY_NOT["offline"], "fleet:b000000000000002": "odd"}))
        st, _h, body = page(a, s, "POST", "/api/fleet/action", [   # (two nodes ticked)
            ("action", "rollout"), ("node", REMOTE + NODE_ID),
            ("node", "fleet:b000000000000002"), ("version", NEW), ("batch", "2"),
            ("canary", REMOTE + NODE_ID), ("force", "on")])
        assert st == 400 and "line-7: " in body and "line-8: odd" in body, body
        name, args, kw = rec.last("start")
        assert args == (NEW, [REMOTE + NODE_ID, "fleet:b000000000000002"]) and kw == {
            "canary": REMOTE + NODE_ID, "batch": 2, "force": True, "by": "admin",
            "ip": "127.0.0.1"}, (args, kw)
        rec.on(rollout, "start", {"state": "running"})
        st, _h, body = page(a, s, "POST", "/api/fleet/action", {
            "action": "rollout", "node": REMOTE + NODE_ID, "version": NEW})
        assert st == 200 and rec.last("start")[2]["canary"] is None, body[:300]
        # the fleet's actions: refused, started
        rec.on(fleet, "act", FleetRefused("busy", "an action runs"))
        st, _h, body = page(a, s, "POST", "/api/fleet/action", {
            "action": "install", "node": REMOTE + NODE_ID, "version": f" {NEW} "})
        assert st == 400 and "An action on the fleet is under way" in body, body
        assert rec.last("act")[2]["version"] == NEW
        rec.on(fleet, "act", {"state": "running"})
        st, _h, body = page(a, s, "POST", "/api/fleet/action", {
            "action": "check", "node": REMOTE + NODE_ID})
        assert st == 200 and rec.last("act")[1] == ("check", [REMOTE + NODE_ID]), body[:200]
    print("the page's buttons: an unknown action, no node, a rollout's batch / release / "
          "refusal (each node's reason) / start, an action refused (busy) or started  OK")


def SELF_KEY(a):
    return str(a.state.config.instance_id)


def test_add_steps():
    with App(config()) as a:
        s = sign_in(a)
        rec = Calls()
        fleet = a.state.fleet
        probe = {"url": "https://n.example:8443", "https": True, "fingerprint": FP,
                 "ca_valid": False}
        rec.on(fleet, "probe", probe)
        base = {"step": "2", "url": "https://n.example:8443", "name": "line-9",
                "may_install": "on", "confirm": "1", "tls_sha256": FP, "how": "create",
                "user": "admin", "password": "the-nodes-pw", "totp": " 123456 "}
        # a token made with History: read too; a node before 3.6.0 gives the fleet scope only
        rec.on(fleet, "enroll_scopes", ("s2n_made", ["fleet-update"]))
        rec.on(fleet, "add", FleetNode(id=NODE_ID, name="line-9", url=probe["url"],
                                       token="s2n_made", tls_sha256=FP))
        st, h, body = page(a, s, "POST", "/api/fleet/add", {**base, "history": "on"})
        assert st == 200 and header(h, "hx-trigger") == "refreshFleet", body[:300]
        assert "before 3.6.0" in body and "line-9" in body, body
        kw = rec.last("enroll_scopes")[2]
        assert kw["scopes"] == ["fleet-update", "history-read"] and kw["totp"] == "123456"
        assert kw["password"] == "the-nodes-pw" and kw["label"].startswith("fleet-here-"), kw
        assert rec.last("add")[2]["token"] == "s2n_made"
        # monitor only, no history: fleet-monitor; the token has what was asked: no note
        rec.on(fleet, "enroll_scopes", ("s2n_made", ["fleet-monitor"]))
        st, _h, body = page(a, s, "POST", "/api/fleet/add", {
            k: v for k, v in base.items() if k != "may_install"})
        assert st == 200 and "before 3.6.0" not in body
        assert rec.last("enroll_scopes")[2]["scopes"] == ["fleet-monitor"]
        # the enrolment refused: logged, the form again with why
        rec.on(fleet, "enroll_scopes", FleetRefused("credentials", "wrong password"))
        n = len(a.lines)
        st, _h, body = page(a, s, "POST", "/api/fleet/add", base)
        assert st == 400 and "The node refused the user name, the password" in body, body
        assert any("could not have a token made on https://n.example:8443: credentials: "
                   "wrong password" in ln for ln in a.lines[n:]), a.lines[n:]
        assert "the-nodes-pw" not in "".join(a.lines), "the password is never logged"
        # the token made, then the node refused: the new fingerprint shown, the token to
        # revoke there
        rec.on(fleet, "enroll_scopes", ("s2n_made", ["fleet-update"]))
        rec.on(fleet, "add", FleetRefused("tls-mismatch", "another certificate",
                                          fingerprint="cd" * 32, ca_valid=True))
        st, _h, body = page(a, s, "POST", "/api/fleet/add", base)
        assert st == 400 and 'name="tls_sha256" value="' + "cd" * 32 in body, body
        assert "revoke it there" in body and "another certificate than the one" in body
        rec_ = [r for r in a.state.read_audit() if r["action"] == "fleet_node_add_failed"]
        assert rec_ and rec_[0]["detail"].startswith(
            "https://n.example:8443: tls-mismatch; the token fleet-here-"), rec_
        assert rec_[0]["user"] == "admin"
        # a token made over plain HTTP: refused before anything is sent
        rec.on(fleet, "probe", {**probe, "url": "http://n.example:8080", "https": False,
                                "fingerprint": ""})
        n = len(rec.calls)
        st, _h, body = page(a, s, "POST", "/api/fleet/add", {
            **base, "url": "http://n.example:8080", "plain_http_trusted": "on"})
        assert st == 400 and "A user name and password are sent only over https://" in body
        assert [c[0] for c in rec.calls[n:]] == ["probe"], rec.calls[n:]
        # a token pasted: none, or one with a space, is said in the page's language
        rec.on(fleet, "probe", probe)
        n = len(rec.calls)
        for token in ("", "two words"):
            st, _h, body = page(a, s, "POST", "/api/fleet/add", {
                **base, "how": "paste", "token": token})
            assert st == 400 and "Enter the node’s REST API token" in body, body
        assert [c[0] for c in rec.calls[n:]] == ["probe"] * 2, rec.calls[n:]
        # config.json can't be written: a failed save like any other's
        for name in ("remove", "confirm"):
            rec.on(fleet, name, FleetRefused("save-failed", "disk full"))
            st, _h, body = page(a, s, "POST", f"/api/fleet/{name}", {"id": NODE_ID})
            assert st == 500 and "disk full" in body, (name, st, body)
        st, got = api(a, "DELETE", f"/api/v1/fleet/nodes/{NODE_ID}")
        assert st == 500 and got["error"] == "save_failed", (st, got)
        # remove and confirm
        rec.on(fleet, "remove", FleetNode(id=NODE_ID))
        st, h, body = page(a, s, "POST", "/api/fleet/remove", {"id": NODE_ID})
        assert (st, body, header(h, "hx-trigger")) == (200, "", "refreshFleet")
        assert rec.last("remove")[1] == (NODE_ID,) and rec.last("remove")[2]["by"] == "admin"
        rec.on(fleet, "remove", FleetRefused("not-found", "no such remote node"))
        st, _h, body = page(a, s, "POST", "/api/fleet/remove", {"id": NODE_ID})
        assert st == 404 and "The node is not on this page any more" in body, body
        rec.on(fleet, "confirm", FleetNode(id=NODE_ID))
        st, h, body = page(a, s, "POST", "/api/fleet/confirm", {"id": NODE_ID,
                                                                "fingerprint": FP})
        assert (st, header(h, "hx-trigger")) == (200, "refreshFleet")
        assert rec.last("confirm")[1] == (NODE_ID, FP)
        rec.on(fleet, "confirm", FleetRefused("tls-mismatch", "another one now"))
        st, _h, body = page(a, s, "POST", "/api/fleet/confirm", {"id": NODE_ID,
                                                                 "fingerprint": FP})
        assert st == 409 and "compare its fingerprint again" in body, body
    print("adding a node: a token made with History: read (an older node: a note), the "
          "enrolment refused (logged, never the password), the node refused after its "
          "token was made (the new fingerprint, revoke it: audited), no credentials over "
          "plain HTTP; remove and confirm and their refusals  OK")


def test_add_checks_first():
    # an address that can't be added is refused before the node makes a token (which nothing
    # would keep), a wrong one in the page's language
    url = "https://10.9.9.1:8443"
    with App(config()) as a:
        s = sign_in(a)
        rec = Calls()
        rec.on(a.state.fleet, "probe", {"url": url, "https": True, "fingerprint": FP,
                                        "ca_valid": False})
        rec.on(a.state.fleet, "enroll_scopes", ("s2n_made", ["fleet-update"]))
        nodes = a.state.config.fleet.nodes
        nodes.append(FleetNode(id=NODE_ID, name="line-7", url=url, token="t", tls_sha256=FP))
        create = {"url": url.upper().replace("HTTPS", "https") + "/", "how": "create",
                  "user": "boss", "password": "pw", "tls_sha256": FP, "confirm": "1",
                  "may_install": "1"}
        st, _h, body = page(a, s, "POST", "/api/fleet/add", {**create, "step": "2"})
        assert st == 400 and "This address is a remote node already." in body, (st, body)
        assert [c[0] for c in rec.calls] == ["probe"] and "revoke it" not in body, rec.calls
        nodes[:] = [FleetNode(id=f"{i:016x}", name=f"n{i}", url=f"https://10.8.0.{i}", token="t")
                    for i in range(FLEET_NODES_MAX)]
        st, _h, body = page(a, s, "POST", "/api/fleet/add", {**create, "step": "2"})
        assert st == 400 and "as many remote nodes as there can be" in body, body
        assert [c[0] for c in rec.calls] == ["probe"] * 2, rec.calls
        nodes.clear()
        turkish = {**s, "Cookie": s["Cookie"] + "; ser2net_lang=tr"}
        st, _h, body = page(a, turkish, "POST", "/api/fleet/add", {"url": "ftp://10.0.0.9"})
        assert st == 400 and "Yapılmadı: " in body and "is not an http" not in body, body
    print("adding a node: a known address, no room and a wrong address (in the page's "
          "language) are refused before the node makes a token  OK")


def test_scan_refusals_translated():
    token = i18n.set_language("tr")
    try:
        for cidr, ports in (("nonsense {0}", [80]), ("10.0.0.0/8", [80]), ("::ffff:a00:0/120", [80]),
                            ("8.8.8.0/24", [80]), ("fe80::/120", [80]), ("10.0.0.0/24", []), ("10.0.0.0/24", [70000])):
            try:
                fleetnet.scan_targets(cidr, ports)
            except fleetnet.ScanRefused as e:
                english = str(e)
            else:
                raise AssertionError(f"not refused: {cidr} {ports}")
            assert routes.scan_refusal_text(english) != english, ("English", english)
        assert "'nonsense {0}'" in routes.scan_refusal_text(
            "'nonsense {0}' is not an address range such as 192.168.1.0/24")
        assert routes.scan_refusal_text("odd") == "odd"
    finally:
        i18n.reset(token)
    print("a scan's refusals, each in the page's language  OK")


def test_surrogates_in_json():
    # an unpaired surrogate escape: 400 like any other wrong value, never an exception
    bad = "\ud800"
    with App(config()) as a:
        for path, body in (("/fleet/actions", {"action": bad, "nodes": ["x"]}),
                           ("/fleet/actions", {"action": "check", "nodes": [bad]}),
                           ("/updates/install", {"version": bad}),
                           ("/updates/rollout", {"version": bad, "nodes": ["x"]}),
                           ("/updates/rollout", {"version": NEW, "nodes": ["x"], bad: 1}),
                           ("/config/restore", {"version": bad})):
            st, got = api(a, "POST", "/api/v1" + path, body)
            assert st == 400 and got["error"] in ("invalid_json", "validation") and \
                "surrogate" in got["detail"], (path, st, got)
        # nested as deep as it gets: a 400 as well
        st, got = api(a, "POST", "/api/v1/updates/install",
                      raw=b'{"version":' + b"[" * 900 + b"]" * 900 + b"}")
        assert st == 400, (st, got)
    print("JSON bodies with an unpaired surrogate escape: 400  OK")


def test_scan_form():
    with App(config()) as a:
        s = sign_in(a)
        rec = Calls()
        fleet = a.state.fleet
        # ports that are no numbers: none (the scan's own refusal)
        st, _h, body = page(a, s, "POST", "/api/fleet/scan", {"cidr": "127.0.0.1/32",
                                                              "ports": "80, http"})
        assert st == 400 and "The scan was not started: 1 to 4 ports" in body, body
        assert 'value="80, http"' in body, "the form keeps what was typed"
        rec.on(fleet, "scan_start", FleetRefused("busy", "a scan is under way"))
        st, _h, body = page(a, s, "POST", "/api/fleet/scan", {"cidr": "10.1.2.0/24",
                                                              "ports": "8080"})
        assert st == 400 and "A scan is under way already." in body, body
        rec.on(fleet, "scan_start", {"state": "running"})
        st, _h, body = page(a, s, "POST", "/api/fleet/scan", {"cidr": " 10.1.2.0/24 ",
                                                              "ports": "8080,8443 443"})
        assert st == 200, body[:300]
        assert rec.last("scan_start")[1] == ("10.1.2.0/24", [8080, 8443, 443])
        # the form: the /24 of this node's private address
        a.state.cluster.advertised = lambda: ("192.168.40.9", 8080, "http")
        st, _h, body = page(a, s, "GET", "/api/fleet/scan-form")
        assert st == 200 and "192.168.40.0/24" in body, body[:500]
    print("the scan form: ports that are no numbers, a scan under way, one started (its "
          "range and ports); the range offered: this node's private /24  OK")


# ---------------------------------------------------------------------------- REST
def test_rest_nodes():
    with App(config()) as a:
        rec = Calls()
        fleet = a.state.fleet
        assert api(a, "GET", "/api/v1/fleet/nodes", token=VIEWER)[0] == 403
        for method, path in (("POST", "/api/v1/fleet/nodes"),
                             ("DELETE", f"/api/v1/fleet/nodes/{NODE_ID}"),
                             ("POST", f"/api/v1/fleet/nodes/{NODE_ID}/certificate"),
                             ("GET", "/api/v1/fleet/actions"),
                             ("POST", "/api/v1/fleet/actions")):
            st, body = api(a, method, path, {}, token=VIEWER)
            assert st == 403 and body["error"] == "forbidden", (path, st, body)
        rec.on(fleet, "survey", [remote_row()])
        st, body = api(a, "GET", "/api/v1/fleet/nodes?fresh=true")
        assert st == 200 and rec.last("survey")[2] == {"fresh": True}
        assert body["nodes"][0]["key"] == REMOTE + NODE_ID and "secret" not in json.dumps(body)
        # adding: malformed bodies
        good = {"url": "https://n.example:8443", "token": "s2n_t"}
        for bad, why in (({**good, "extra": 1}, "unknown field(s): extra"),
                         ({"token": "t"}, "url and token"), ({**good, "token": 5}, "url"),
                         ({**good, "name": 5}, "url"), ({**good, "tls_sha256": 1}, "url"),
                         ({**good, "may_install": "yes"}, "url"),
                         ({**good, "plain_http_trusted": 1}, "url")):
            st, body = api(a, "POST", "/api/v1/fleet/nodes", bad)
            assert st == 400 and body["error"] == "invalid_request" and why in body["detail"], \
                (bad, st, body)
        st, body = api(a, "POST", "/api/v1/fleet/nodes", raw=b"[1, 2]")
        assert st == 400 and body["error"] == "invalid_json", body
        # its refusals and their statuses
        for e, status in ((FleetRefused("unreachable", "timed out"), 502),
                          (FleetRefused("invalid", "bad"), 400),
                          (FleetRefused("exists", "there"), 409),
                          (FleetRefused("token-refused", "403"), 409)):
            rec.on(fleet, "add", e)
            st, body = api(a, "POST", "/api/v1/fleet/nodes", good)
            assert st == status and body == {"error": e.code.replace("-", "_"),
                                             "detail": str(e)}, (e.code, st, body)
        rec.on(fleet, "add", FleetRefused("tls-unconfirmed", "confirm it", fingerprint=FP,
                                          ca_valid=False))
        st, body = api(a, "POST", "/api/v1/fleet/nodes", good)
        assert st == 409 and body == {"error": "tls_unconfirmed", "detail": "confirm it",
                                      "tls_sha256": FP, "ca_valid": False}, body
        # added: as the table has it, or its key alone
        rec.on(fleet, "add", FleetNode(id=NODE_ID, name="line-7", url=good["url"]))
        st, body = api(a, "POST", "/api/v1/fleet/nodes", {**good, "may_install": False})
        assert st == 201 and body["name"] == "line-7" and body["kind"] == "remote", body
        assert rec.last("add")[2]["may_install"] is False and rec.last("add")[2][
            "by"] == "api-token"
        rec.on(fleet, "survey", [])
        st, body = api(a, "POST", "/api/v1/fleet/nodes", good)
        assert (st, body) == (201, {"key": REMOTE + NODE_ID}), body
        # removing (its key or its id)
        rec.on(fleet, "remove", FleetNode(id=NODE_ID))
        st, body = api(a, "DELETE", f"/api/v1/fleet/nodes/{REMOTE}{NODE_ID}")
        assert (st, body) == (200, {"deleted": REMOTE + NODE_ID}) and rec.last(
            "remove")[1] == (NODE_ID,)
        rec.on(fleet, "remove", FleetRefused("not-found", "no such remote node"))
        st, body = api(a, "DELETE", f"/api/v1/fleet/nodes/{NODE_ID}")
        assert st == 404 and body["error"] == "not_found", body
        # the certificate
        path = f"/api/v1/fleet/nodes/{REMOTE}{NODE_ID}/certificate"
        for bad in ({}, {"tls_sha256": 5}, {"tls_sha256": FP, "x": 1}):
            st, body = api(a, "POST", path, bad)
            assert st == 400 and body["error"] == "invalid_request", (bad, body)
        assert api(a, "POST", path, raw=b"nope")[0] == 400
        rec.on(fleet, "confirm", FleetRefused("tls-mismatch", "another", fingerprint=FP))
        st, body = api(a, "POST", path, {"tls_sha256": "cd" * 32})
        assert st == 409 and body["tls_sha256"] == FP, body
        rec.on(fleet, "confirm", FleetNode(id=NODE_ID))
        st, body = api(a, "POST", path, {"tls_sha256": "CD" * 32})
        assert (st, body) == (200, {"key": REMOTE + NODE_ID, "tls_sha256": "cd" * 32}), body
        assert rec.last("confirm")[1] == (NODE_ID, "CD" * 32)
    print("REST nodes: an admin's token only; the list (no token); adding (every malformed "
          "body, each refusal's status, the fingerprint), removing, the certificate  OK")


def test_rest_actions():
    with App(config()) as a:
        rec = Calls()
        fleet, rollout = a.state.fleet, a.state.rollout
        st, body = api(a, "GET", "/api/v1/fleet/actions")
        assert st == 200 and body["action"] == {"state": "none"} and "rollout" in body, body
        keys = [REMOTE + NODE_ID]
        for bad in ({"action": "check", "nodes": keys, "extra": 1},
                    {"action": "reboot", "nodes": keys}, {"action": "check", "nodes": []},
                    {"action": "check", "nodes": "x"}, {"action": "check", "nodes": [""]},
                    {"action": "check", "nodes": keys, "version": 5},
                    {"action": "check", "nodes": keys, "force": "yes"},
                    {"action": "rollout", "nodes": keys, "batch": True},
                    {"action": "rollout", "nodes": keys, "batch": 0},
                    {"action": "rollout", "nodes": keys, "batch": 1000},
                    {"action": "rollout", "nodes": keys, "canary": 5}):
            st, body = api(a, "POST", "/api/v1/fleet/actions", bad)
            assert st == 400 and body["error"] == "invalid_request", (bad, st, body)
        assert "unknown field(s): extra" in api(a, "POST", "/api/v1/fleet/actions", {
            "action": "check", "nodes": keys, "extra": 1})[1]["detail"]
        assert api(a, "POST", "/api/v1/fleet/actions", raw=b"{")[1]["error"] == "invalid_json"
        st, body = api(a, "POST", "/api/v1/fleet/actions", {"action": "rollout", "nodes": keys})
        assert st == 400 and "the release to roll out" in body["detail"], body
        rec.on(rollout, "start", RolloutRefused("not-eligible", "no", {keys[0]: "offline"}))
        st, body = api(a, "POST", "/api/v1/fleet/actions", {
            "action": "rollout", "nodes": keys, "version": f" {NEW} ", "batch": 3,
            "canary": keys[0], "force": True})
        assert (st, body) == (409, {"error": "not_eligible", "detail": "no",
                                    "nodes": {keys[0]: "offline"}}), body
        assert rec.last("start")[1] == (NEW, keys) and rec.last("start")[2] == {
            "canary": keys[0], "batch": 3, "force": True, "by": "api-token", "ip": "127.0.0.1"}
        rec.on(rollout, "start", RolloutRefused("busy", "one runs"))
        st, body = api(a, "POST", "/api/v1/fleet/actions", {"action": "rollout",
                                                            "nodes": keys, "version": NEW})
        assert (st, body) == (409, {"error": "busy", "detail": "one runs"}), body
        rec.on(rollout, "start", {"state": "running"})
        st, body = api(a, "POST", "/api/v1/fleet/actions", {"action": "rollout",
                                                            "nodes": keys, "version": NEW})
        assert (st, body) == (202, {"rollout": {"state": "running"}}), body
        assert rec.last("start")[2]["canary"] is None
        for e, status in ((FleetRefused("not-found", "not a node of this page: x"), 404),
                          (FleetRefused("busy", "an action runs"), 409),
                          (FleetRefused("invalid", "not a release"), 400)):
            rec.on(fleet, "act", e)
            st, body = api(a, "POST", "/api/v1/fleet/actions", {"action": "install",
                                                                "nodes": keys})
            assert st == status and body["error"] == e.code.replace("-", "_"), (st, body)
        rec.on(fleet, "act", {"state": "running", "nodes": []})
        st, body = api(a, "POST", "/api/v1/fleet/actions", {
            "action": "approve", "nodes": keys, "version": NEW, "force": False})
        assert (st, body) == (202, {"action": {"state": "running", "nodes": []}}), body
        assert rec.last("act")[2] == {"version": NEW, "force": False, "by": "api-token",
                                      "ip": "127.0.0.1"}
    print("REST actions: every malformed body, a rollout without a release, refused (with "
          "its nodes) or started (202), an action refused (404 / 409 / 400) or started  OK")


def test_enroll_limits():
    body = {"user": "admin", "password": PW, "scope": "fleet-monitor", "label": "fleet-x"}
    with App({"instance_id": "5e1f000000000003"}) as a:   # (no password set yet)
        st, got = api(a, "POST", "/api/v1/fleet/enroll", body, token=None)
        assert (st, got) == (503, {"error": "setup_incomplete"}), (st, got)
    with App(config()) as a:
        st, got = api(a, "POST", "/api/v1/fleet/enroll", token=None,
                      raw=json.dumps({**body, "label": "x" * 20000}).encode())
        assert st == 413, (st, got)
        assert a.state.config.scoped_api_tokens == []
        # too many sign-ins at once
        work = a.state.password_work
        kept = work.busy
        work.busy = lambda: True
        try:
            st, got = api(a, "POST", "/api/v1/fleet/enroll", body, token=None)
        finally:
            work.busy = kept
        assert st == 429 and got["error"] == "busy", got
        assert not a.state.rate_limiter.blocked("127.0.0.1")
        # no room for another token
        a.state.config.api_tokens += [
            ApiToken(id=f"{i:016x}", name=f"t{i}", sha256=auth.hash_token(f"s2n_{i}"),
                     role="viewer", created=1700000000.0) for i in range(API_TOKENS_MAX - 1)]
        st, got = api(a, "POST", "/api/v1/fleet/enroll", body, token=None)
        assert st == 409 and got["error"] == "conflict" and str(API_TOKENS_MAX) in \
            got["detail"], got
        assert a.state.config.scoped_api_tokens == []
        a.state.config.api_tokens[1:] = []
        st, got = api(a, "POST", "/api/v1/fleet/enroll", body, token=None)
        assert st == 201 and got["scopes"] == ["fleet-monitor"], got
    print("the enrolment: no password set yet (503), a body over its limit (413), too many "
          "sign-ins at once (429), no room for another token (409)  OK")


def main():
    test_texts()
    test_page_access()
    test_actions()
    test_add_steps()
    test_add_checks_first()
    test_scan_refusals_translated()
    test_surrogates_in_json()
    test_scan_form()
    test_rest_nodes()
    test_rest_actions()
    test_enroll_limits()
    print("\nPASS: the Fleet updates page's routes and REST API")


if __name__ == "__main__":
    main()
