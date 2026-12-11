"""REST API tokens with a scope (3.5.0: config.ScopedToken, web/auth.py SCOPE_ROUTES) and the
Fleet updates enrolment (POST /api/v1/fleet/enroll, web/routes/fleet.py), in this process:

  * a token with the scope "Fleet: monitor" reaches GET /api/v1/info, /status, /health and
    /updates and nothing else: every other route of the REST API (each method the app
    registers) answers 403 forbidden for it, and so do the CAN stream's WebSocket and the
    web UI's pages (no session from a token); "Fleet: monitor and update" also reaches
    POST /api/v1/updates, .../install and .../approve, which check, install and approve as
    an admin's token does (403 for a viewer or an operator token); no scope reaches the
    rollout's or the fleet's own routes; /api/v1/info tells each token its role and scope;
  * scoped tokens in config.json: scoped_api_tokens, written only when there are some,
    loaded back as they were; one without a scope or with an unknown one is ignored (a
    note: never read as a token with a role); Settings -> API tokens makes them ("Fleet:
    monitor", "Fleet: monitor and update"), lists them with their scope and revokes them;
  * the enrolment: a local admin's password makes a token with the scope asked for (201,
    shown once, audited as api_token_enroll, which works at once); a wrong password, an
    unknown name, a directory (LDAP) account and an SSO account: 401 the same way, recorded
    as fleet_enroll_failed, no token; an operator: 403; two-factor sign-in: the code is
    needed (totp_required), a wrong one is refused and counted per account, a right one
    works once (not again); the sign-in's limits: after the failures one address may
    have, 429 also with the right password; only application/json (415); a name taken:
    409; the credentials are in no answer, log line or audit record.

Run: python3 tests/test_fleet_tokens.py
"""
import json
import time

from _asgi import App, cookies

from ser2netweb.config import AppConfig, ScopedToken
from ser2netweb.web import auth, totp
from ser2netweb.web.starlette_compat import Route

PW = "fleet-admin-pass-1"
OP_PW = "fleet-op-pass-1"
CSRF = "fleet-tokens-csrf"
TOKENS = {"monitor": "s2n_fleet_monitor_token_for_tests", "update": "s2n_fleet_update_token",
          "viewer": "s2n_viewer_token_for_the_fleet", "admin": "s2n_admin_token_for_the_fleet"}
SECRET = totp.new_secret()


def config(**more):
    return {
        "instance_id": "f1ee7000000000a1",
        "admin_ui": {"node_name": "line-3"},
        "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                   "role": "admin", "pwd_version": 1},
                  {"username": "op", "password_hash": auth.hash_password(OP_PW),
                   "role": "operator", "pwd_version": 1},
                  {"username": "twofa", "password_hash": auth.hash_password(PW),
                   "role": "admin", "pwd_version": 1, "totp_secret": SECRET},
                  {"username": "jdoe", "password_hash": "", "role": "admin", "source": "ldap",
                   "pwd_version": 1},
                  {"username": "sso.user", "password_hash": "", "role": "admin",
                   "source": "oidc", "pwd_version": 1}],
        "api_token_hash": auth.hash_token(TOKENS["admin"]), "api_token_role": "admin",
        "api_tokens": [{"id": "00000000000000b1", "name": "viewer",
                        "sha256": auth.hash_token(TOKENS["viewer"]), "role": "viewer",
                        "created": 1700000000, "expires": 0}],
        "scoped_api_tokens": [
            {"id": "00000000000000c1", "name": "fleet-mon",
             "sha256": auth.hash_token(TOKENS["monitor"]), "scope": "fleet-monitor",
             "created": 1700000000, "expires": 0},
            {"id": "00000000000000c2", "name": "fleet-upd",
             "sha256": auth.hash_token(TOKENS["update"]), "scope": "fleet-update",
             "created": 1700000000, "expires": 0}],
        "updates": {"mode": "notify", "sources": [{"kind": "github"}]},
        **more}


def api(a, method, path, token=None, body=None, client="127.0.0.1", headers=None):
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    st, h, text = a.call(method, path, json_body=body, headers=hdrs, client=client)
    try:
        return st, json.loads(text)
    except ValueError:
        return st, text


ALLOWED = {
    "monitor": {("GET", "/api/v1/info"), ("GET", "/api/v1/status"), ("GET", "/api/v1/health"),
                ("GET", "/api/v1/updates")},
}
ALLOWED["update"] = ALLOWED["monitor"] | {("POST", "/api/v1/updates"),
                                          ("POST", "/api/v1/updates/install"),
                                          ("POST", "/api/v1/updates/approve")}


def _probe_path(path):
    return (path.replace("{mid}", "nosuchmap").replace("{bid}", "nosuchbus")
            .replace("{name}", "x").replace("{action}", "start").replace("{nid}", "0" * 16)
            .replace("{rid}", "x").replace("{jid}", "x").replace("{lid}", "x")
            .replace("{tid}", "x").replace("{sid}", "x").replace("{cid}", "x")
            .replace("{fmt}", "x").replace("{what}", "x").replace("{kind}", "x"))


def _api_routes(a):
    out = []
    for r in a.app.routes:
        if isinstance(r, Route) and r.path.startswith("/api/v1"):
            for m in sorted(r.methods or ()):
                if m != "HEAD":
                    out.append((m, r.path))
    return out


def test_scopes_reach_their_routes_only():
    with App(config()) as a:
        routes = _api_routes(a)
        assert ("POST", "/api/v1/fleet/enroll") in routes and len(routes) > 60, routes
        for which in ("monitor", "update"):
            for method, path in routes:
                if path in ("/api/v1/openapi.json", "/api/v1/fleet/enroll"):
                    continue   # (no token at all: public, or a password instead)
                st, doc = api(a, method, _probe_path(path), TOKENS[which],
                              body={} if method in ("POST", "PUT", "PATCH") else None)
                if (method, path) in ALLOWED[which]:
                    assert st != 403 and st != 401, (which, method, path, st, doc)
                else:
                    assert st == 403 and doc.get("error") == "forbidden" and "scope" in \
                        doc.get("detail", ""), (which, method, path, st, doc)
        # the CAN stream's WebSocket: refused for a scoped token (default deny)
        msg = a.websocket("/api/v1/can/buses/nosuchbus/stream",
                          headers={"Authorization": f"Bearer {TOKENS['update']}"})
        assert msg["type"] in ("websocket.close", "websocket.http.response.start") and \
            (msg.get("code") in (1008, 4403) or msg.get("status") == 403), msg
        # a page: a token is no session
        st, h, _b = a.call("GET", "/settings",
                           headers={"Authorization": f"Bearer {TOKENS['update']}"})
        assert st in (303, 401), st
        # /info tells the caller what it is
        st, info = api(a, "GET", "/api/v1/info", TOKENS["monitor"])
        assert st == 200 and info["caller"] == {"role": "viewer", "scope": "fleet-monitor"}, info
        assert info["name"] == "line-3" and info["id"] == "f1ee7000000000a1" and \
            "fleet" in info["features"] and info["api"] == "1.9.0", info
        st, info = api(a, "GET", "/api/v1/info", TOKENS["admin"])
        assert info["caller"] == {"role": "admin", "scope": ""}, info
        # what the update scope may do: as an admin's token; the others may not
        st, doc = api(a, "POST", "/api/v1/updates/approve", TOKENS["update"],
                      {"version": "9.9.9"})
        assert st == 409 and doc["error"] == "not_auto", (st, doc)
        st, doc = api(a, "POST", "/api/v1/updates/install", TOKENS["update"],
                      {"version": "9.9.9"})
        assert st == 409 and doc["error"] == "not_found", (st, doc)
        for token in ("viewer", "monitor"):
            st, doc = api(a, "POST", "/api/v1/updates/approve", TOKENS[token],
                          {"version": "9.9.9"})
            assert st == 403, (token, st, doc)
        # GET /updates: the ring in every mode (also off)
        st, doc = api(a, "GET", "/api/v1/updates", TOKENS["monitor"])
        assert st == 200 and doc["ring"] == "main" and doc["ring_wait_days"] == 0, doc
        a.state.config.updates.mode = "off"
        a.state.config.updates.ring, a.state.config.updates.ring_wait_days = "early", 0
        st, doc = api(a, "GET", "/api/v1/updates", TOKENS["monitor"])
        assert doc == {"mode": "off", "current": doc["current"], "state": "off",
                       "ring": "early", "ring_wait_days": 0}, doc
    print("scoped tokens: Fleet: monitor reaches GET /info, /status, /health, /updates only; "
          "Fleet: monitor and update also POST /updates, .../install, .../approve (as an "
          "admin's token); every other route of the REST API, the CAN stream and the pages "
          "refuse them (403); /info names the node and the caller; the ring in GET /updates "
          "in every mode  OK")


def test_config_round_trip():
    cfg = AppConfig.from_dict(config())
    assert cfg.load_notes == [], cfg.load_notes
    assert [(t.name, t.scope, t.role) for t in cfg.scoped_api_tokens] == [
        ("fleet-mon", "fleet-monitor", "viewer"), ("fleet-upd", "fleet-update", "viewer")]
    saved = json.loads(json.dumps(cfg.to_dict()))
    assert saved["scoped_api_tokens"] == [
        {"id": "00000000000000c1", "name": "fleet-mon",
         "sha256": auth.hash_token(TOKENS["monitor"]), "scope": "fleet-monitor",
         "created": 1700000000.0, "expires": 0.0},
        {"id": "00000000000000c2", "name": "fleet-upd",
         "sha256": auth.hash_token(TOKENS["update"]), "scope": "fleet-update",
         "created": 1700000000.0, "expires": 0.0}], saved["scoped_api_tokens"]
    assert "fleet" not in saved   # (no remote node: not written)
    assert AppConfig.from_dict(saved).to_dict() == cfg.to_dict()
    none = AppConfig.from_dict({}).to_dict()
    assert "scoped_api_tokens" not in none and "fleet" not in none
    odd = AppConfig.from_dict(config(scoped_api_tokens=[
        {"name": "x", "sha256": "a" * 64, "scope": "admin"},
        {"name": "y", "sha256": "a" * 64},
        {"name": "viewer", "sha256": "b" * 64, "scope": "fleet-monitor"},
        "nonsense"]))
    assert [(t.name, t.scope) for t in odd.scoped_api_tokens] == [
        ("token-" + odd.scoped_api_tokens[0].id[:6], "fleet-monitor")], odd.scoped_api_tokens
    assert sum("is not a token with a scope" in n for n in odd.load_notes) == 3, odd.load_notes
    assert any("is taken" in n for n in odd.load_notes), odd.load_notes
    assert isinstance(odd.scoped_api_tokens[0], ScopedToken)
    odd.validate()
    print("config.json: scoped_api_tokens written only when there are some, loaded back as "
          "they were; one without a known scope ignored with a note (never a token with a "
          "role); a name taken by another token renamed  OK")


def _sign_in(a, user="admin", pw=PW):
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": pw,
                                                 "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def test_settings_tokens():
    with App(config(scoped_api_tokens=[])) as a:
        cookie = _sign_in(a)
        for name, role in (("mon-a", "fleet-monitor"), ("upd-a", "fleet-update")):
            st, h, _ = a.call("POST", "/settings/api-tokens",
                              fields={"_csrf": CSRF, "name": name, "role": role,
                                      "expires_days": ""}, headers={"Cookie": cookie})
            assert st == 303, st
        got = [(t.name, t.scope) for t in a.state.config.scoped_api_tokens]
        assert got == [("mon-a", "fleet-monitor"), ("upd-a", "fleet-update")], got
        assert not [t for t in a.state.config.api_tokens if t.name in ("mon-a", "upd-a")]
        st, _h, page = a.call("GET", "/settings", headers={"Cookie": cookie})
        section = page.split('id="api-token"', 1)[1].split("</section>", 1)[0]
        assert "Fleet: monitor and update" in section and \
            '<option value="fleet-monitor"' in section, section[:2000]
        assert section.count("Fleet: monitor</td>") == 1, section
        # the same name as another token: refused
        st, h, _ = a.call("POST", "/settings/api-tokens",
                          fields={"_csrf": CSRF, "name": "viewer", "role": "fleet-update",
                                  "expires_days": ""}, headers={"Cookie": cookie})
        assert len(a.state.config.scoped_api_tokens) == 2
        tid = a.state.config.scoped_api_tokens[0].id
        st, h, _ = a.call("POST", "/settings/api-tokens/revoke",
                          fields={"_csrf": CSRF, "id": tid}, headers={"Cookie": cookie})
        assert st == 303 and [t.name for t in a.state.config.scoped_api_tokens] == ["upd-a"]
        saved = json.load(open(a.state.store.path, encoding="utf-8"))
        assert [t["name"] for t in saved["scoped_api_tokens"]] == ["upd-a"], saved
        creates = [r for r in a.state.read_audit() if r["action"] == "api_token_create"]
        assert {r["detail"] for r in creates} == {"mon-a:fleet-monitor", "upd-a:fleet-update"}
    print("Settings -> API tokens: makes tokens with the scopes Fleet: monitor and Fleet: "
          "monitor and update (scoped_api_tokens), lists them with their scope, revokes them; "
          "audited  OK")


def enroll(a, body, client="10.0.0.9", ctype="application/json"):
    raw = json.dumps(body).encode() if ctype == "application/json" else json.dumps(
        body).encode()
    st, _h, text = a.call("POST", "/api/v1/fleet/enroll", raw_body=raw,
                          headers={"Content-Type": ctype}, client=client)
    try:
        return st, json.loads(text)
    except ValueError:
        return st, text


def test_enroll():
    body = {"user": "admin", "password": PW, "scope": "fleet-update", "label": "fleet-hq"}
    with App(config(scoped_api_tokens=[])) as a:
        st, doc = enroll(a, body)
        assert st == 201 and doc["scope"] == "fleet-update" and doc["name"] == "fleet-hq" \
            and doc["token"].startswith("s2n_"), (st, doc)
        made = a.state.config.scoped_api_tokens
        assert [(t.name, t.scope) for t in made] == [("fleet-hq", "fleet-update")]
        assert made[0].sha256 == auth.hash_token(doc["token"])
        assert api(a, "GET", "/api/v1/updates", doc["token"])[0] == 200
        assert api(a, "GET", "/api/v1/mappings", doc["token"])[0] == 403
        records = [r for r in a.state.read_audit() if r["action"] == "api_token_enroll"]
        assert len(records) == 1 and records[0]["detail"] == "fleet-hq:fleet-update" and \
            records[0]["user"] == "admin" and records[0]["ip"] == "10.0.0.9", records
        # the name taken: 409
        st, doc2 = enroll(a, body, client="10.0.0.10")
        assert st == 409 and doc2["error"] == "conflict", (st, doc2)
        # monitor only
        st, doc3 = enroll(a, {**body, "scope": "fleet-monitor", "label": "fleet-ro"},
                          client="10.0.0.10")
        assert st == 201 and a.state.config.scoped_api_tokens[-1].scope == "fleet-monitor"
        assert api(a, "POST", "/api/v1/updates", doc3["token"], {})[0] == 403
        # wrong password, unknown name, directory and SSO accounts: the same 401, no token
        n = len(a.state.config.scoped_api_tokens)
        for i, (user, pw) in enumerate((("admin", "wrong"), ("nobody", PW), ("jdoe", PW),
                                        ("sso.user", PW))):
            st, doc = enroll(a, {**body, "user": user, "password": pw, "label": f"x{i}"},
                             client=f"10.0.1.{i}")
            assert st == 401 and doc["error"] == "unauthorized" and \
                "not a local account" in doc["detail"], (user, st, doc)
        assert len(a.state.config.scoped_api_tokens) == n
        failed = [r for r in a.state.read_audit() if r["action"] == "fleet_enroll_failed"]
        assert [r["user"] for r in reversed(failed)] == ["admin", auth.UNKNOWN_USER, "jdoe",
                                               "sso.user"], failed
        # an operator: 403
        st, doc = enroll(a, {**body, "user": "op", "password": OP_PW, "label": "x9"},
                         client="10.0.2.1")
        assert st == 403 and doc["error"] == "forbidden", (st, doc)
        # not JSON, nonsense
        st, doc = enroll(a, body, ctype="text/plain", client="10.0.2.2")
        assert st == 415, (st, doc)
        for bad in ({**body, "scope": "admin"}, {**body, "label": "a b"},
                    {**body, "extra": 1}, {"user": "admin"}):
            st, doc = enroll(a, bad, client="10.0.2.3")
            assert st == 400 and doc["error"] == "invalid_request", (bad, st, doc)
        # the credentials are nowhere
        text = "\n".join(a.lines) + json.dumps(a.state.read_audit())
        assert PW not in text and OP_PW not in text, "a password in the log"
        assert "password" not in json.dumps(a.state.config.to_dict()["scoped_api_tokens"])
    print("enrolment: a local admin's password makes a token with the scope asked for (201, "
          "audited, it works at once and only in its scope); a wrong password, an unknown "
          "name, a directory and an SSO account: 401 alike, recorded, no token; an operator "
          "403; not JSON 415; nonsense 400; a name taken 409; the password in no log line  OK")


def test_enroll_two_factor_and_limits():
    body = {"user": "twofa", "password": PW, "scope": "fleet-update", "label": "fleet-2fa"}
    with App(config(scoped_api_tokens=[])) as a:
        st, doc = enroll(a, body, client="10.0.3.1")
        assert st == 401 and doc["error"] == "totp_required", (st, doc)
        st, doc = enroll(a, {**body, "totp": "000000"}, client="10.0.3.1")
        assert st == 401 and doc["detail"] == "wrong two-factor code", (st, doc)
        assert a.state.totp_limiter.blocked("twofa") is False
        code = totp.code_at(SECRET, time.time())
        st, doc = enroll(a, {**body, "totp": code}, client="10.0.3.1")
        assert st == 201, (st, doc)
        # the same code again: refused (used up), even under another label
        st, doc = enroll(a, {**body, "totp": code, "label": "fleet-2fa-b"}, client="10.0.3.2")
        assert st == 401 and doc["detail"] == "wrong two-factor code", (st, doc)
        failed = [r for r in a.state.read_audit() if r["action"] == "fleet_enroll_failed"]
        assert [r["detail"] for r in failed] == ["wrong two-factor code"] * 2, failed
        # wrong codes count per account: shared with the sign-in's code step
        for i in range(5):
            a.state.totp_limiter.record_failure("twofa")
        st, doc = enroll(a, {**body, "totp": totp.code_at(SECRET, time.time() + 30),
                             "label": "fleet-2fa-c"}, client="10.0.3.3")
        assert st == 429, (st, doc)
    with App(config(scoped_api_tokens=[])) as a:
        # the sign-in's limit per address: then even the right password is refused
        limit = a.state.rate_limiter.max_attempts
        for _ in range(limit):
            st, _doc = enroll(a, {"user": "admin", "password": "nope", "scope": "fleet-update",
                                  "label": "fleet-lock"}, client="10.0.4.1")
            assert st == 401
        st, doc = enroll(a, {"user": "admin", "password": PW, "scope": "fleet-update",
                             "label": "fleet-lock"}, client="10.0.4.1")
        assert st == 429 and doc["error"] == "too_many_attempts", (st, doc)
        assert not a.state.config.scoped_api_tokens
        # ... and per user name, from any address
        names = a.state.name_limiter.max_attempts
        for i in range(names):
            enroll(a, {"user": "op", "password": "nope", "scope": "fleet-update",
                       "label": "fleet-lock"}, client=f"10.0.5.{i}")
        st, doc = enroll(a, {"user": "op", "password": OP_PW, "scope": "fleet-update",
                             "label": "fleet-lock"}, client="10.0.6.1")
        assert st == 429, (st, doc)
        # the sign-in page is locked for that address too (one limiter)
        st, _h, page = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                         "_csrf": CSRF},
                              headers={"Cookie": f"ser2net_csrf={CSRF}"}, client="10.0.4.1")
        assert st == 429, st
    print("enrolment, two-factor sign-in and limits: the code is needed, a wrong one refused "
          "and counted for the account (with the sign-in's code step), a right one works "
          "once; the sign-in's limits per address and per user name hold (429), shared with "
          "the sign-in page  OK")


def main():
    test_config_round_trip()
    test_scopes_reach_their_routes_only()
    test_settings_tokens()
    test_enroll()
    test_enroll_two_factor_and_limits()
    print("\nPASS: tokens with a scope, the Fleet updates enrolment")


if __name__ == "__main__":
    main()
