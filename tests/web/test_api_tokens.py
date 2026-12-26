"""Named REST API tokens: several tokens, each with a name, a role and an optional expiry.

  * config: a config.json without api_tokens loads and saves exactly as before (no new
    key); api_tokens entries are normalized on load — no valid sha256: left out, a role
    that isn't one: viewer, a bad or doubled name or id: a new one — each with a note, and
    the config stays valid;
  * the token of api_token_hash keeps working with its role and its audit name
    'api-token'; Settings adds named tokens (shown once), each with its own role: a viewer
    token can't write and gets the MQTT password masked even while the main token is admin;
    the audit log names the token (api-token:NAME); /api/v1/metrics takes any of them;
  * an expired token gets 401 "API token expired"; revoking one token leaves the others
    working, also the main one's revoke while named tokens exist; with no token at all the
    API answers api_token_not_configured;
  * Settings refuses a bad name, a taken name, a role other than viewer/operator and a bad
    number of days; it shows when each token was last used (in memory, nothing saved);
  * restoring a backup keeps the current tokens unless its accounts are restored too;
  * personal access tokens (an account's own, config.json's personal_tokens): kept as
    written (those of accounts that no longer exist are dropped at load, with a note), a
    token acts with the lower of its role and its account's role now, its audit name names
    the account, it is refused while its account can't sign in (LDAP off) and for a change
    when the account is a viewer, and it goes with its account (prune_personal_tokens).
    The Settings form (Access tokens) is checked end to end in test_can_api;
  * an admin's switch for them (personal_tokens_enabled, Settings -> Access tokens): a
    config.json without it (3.3 and older) loads with them on and is saved without the key;
    off, it is written as false, the tokens are kept but refused (401 "personal access
    tokens are switched off", an open CAN stream too), none can be made, the page says so
    (and a CAN bus's page, which tells how a client connects), the change is audited; on
    again, the same tokens work. Only an admin switches it, only JSON true is on, it is
    saved while start-up tolerates a broken admin UI setting (a part of its own), and a
    backup restore takes it only with the accounts and credentials (its preview names it
    among those).

Run: python3 tests/web/test_api_tokens.py
"""
import functools
import html
import json
import os
import re
import urllib.error
import urllib.request

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port

from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.web.auth import hash_password, hash_token

MAIN = "s2n_api-tokens-main-admin-token"
OLD = "s2n_api-tokens-expired-token"


def test_config():
    legacy = {"api_token_hash": hash_token(MAIN), "users": [], "mappings": []}
    cfg = AppConfig.from_dict(legacy)
    assert cfg.api_tokens == [] and not cfg.load_notes and cfg.api_token_role == "admin"
    out = cfg.to_dict()
    assert "api_tokens" not in out and out["api_token_hash"] == hash_token(MAIN), out.keys()
    good = {"id": "0123456789abcdef", "name": "mon", "sha256": "a" * 64, "role": "Viewer",
            "created": 1700000000, "expires": 0}
    cfg = AppConfig.from_dict({**legacy, "api_tokens": [
        good, {"name": "nohash"}, {"sha256": "zz"}, "not a dict",
        {"id": "0123456789abcdef", "name": "mon", "sha256": "B" * 64, "role": "root"},
        {"name": "bad name!", "sha256": "c" * 64, "role": "operator", "expires": "soon"}]})
    cfg.validate()
    names = [(t.name, t.role, t.sha256[:1]) for t in cfg.api_tokens]
    assert names[0] == ("mon", "viewer", "a"), names
    assert [n[1:] for n in names[1:]] == [("viewer", "b"), ("operator", "c")], names
    assert names[1][0].startswith("token-") and names[2][0].startswith("token-"), names
    ids = [t.id for t in cfg.api_tokens]
    assert len(set(ids)) == 3 and ids[0] == "0123456789abcdef", ids
    assert cfg.api_tokens[2].expires == 0.0
    notes = "\n".join(cfg.load_notes)
    assert notes.count("has no valid sha256") == 3 and "'root'" in notes and "'bad name!'" in notes, notes
    again = AppConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
    assert again.api_tokens == cfg.api_tokens and not again.load_notes, again.load_notes
    print("config: no api_tokens -> as before (no new key); entries normalized on load with "
          "notes; round trip stable  OK")


def call(base, method, path, token, body=None):
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as e:
        r = e
    text = r.read()
    try:
        doc = json.loads(text)
    except ValueError:
        doc = text.decode()
    return (r.status if hasattr(r, "status") else r.code), doc


def mapping(name, **extra):
    return dict({"name": name, "enabled": False, "kind": "net",
                 "serial": {"port": f"/dev/ser2net-api-tokens-{name}"},
                 "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()}},
                **extra)


def test_tokens():
    config = {"users": [{"username": "admin", "password_hash": hash_password("tokenpass1"),
                         "role": "admin", "pwd_version": 1}],
              "api_token_hash": hash_token(MAIN),   # no api_token_role: a v2.2 token, admin
              "api_tokens": [{"id": "00000000000000aa", "name": "old", "role": "operator",
                              "sha256": hash_token(OLD), "created": 1, "expires": 2}],
              "mappings": [mapping("secret", mqtt={"enabled": False, "password": "broker-pw"})]}
    with Server(config) as srv:
        base = srv.base
        admin = Browser(base)
        admin.login("admin", "tokenpass1")

        def create(name, role, days=""):
            st, _, page = admin.post("/settings/api-tokens",
                                     {"name": name, "role": role, "expires_days": days})
            assert st == 200, st
            m = re.search(r"s2n_[A-Za-z0-9_\-]+", page)
            return m.group(0) if m else page

        monitor = create("monitor", "viewer")
        deploy = create("deploy", "operator", "1")
        assert monitor.startswith("s2n_") and deploy.startswith("s2n_"), (monitor[:200], deploy[:200])
        saved = srv.saved_config()
        assert saved["api_token_hash"] == hash_token(MAIN) and saved["api_token_role"] == "admin"
        stored = {t["name"]: t for t in saved["api_tokens"]}
        assert stored["monitor"]["sha256"] == hash_token(monitor) and monitor not in json.dumps(saved)
        assert stored["monitor"]["expires"] == 0 and stored["deploy"]["role"] == "operator"
        assert 86000 < stored["deploy"]["expires"] - stored["deploy"]["created"] <= 86400
        print("settings: named tokens created (shown once, only the hash saved); the main "
              "token's keys unchanged  OK")

        # ---- each token with its own role ----
        st, doc = call(base, "GET", "/api/v1/mappings", MAIN)
        assert st == 200 and doc["mappings"][0]["mqtt"]["password"] == "broker-pw"
        st, doc = call(base, "GET", "/api/v1/mappings", monitor)
        assert st == 200 and doc["mappings"][0]["mqtt"]["password"] == "********", doc
        st, doc = call(base, "POST", "/api/v1/mappings", monitor, mapping("m-made"))
        assert st == 403 and doc["error"] == "forbidden", (st, doc)
        st, doc = call(base, "POST", "/api/v1/mappings", deploy, mapping("d-made"))
        assert st == 201, (st, doc)
        st, doc = call(base, "POST", "/api/v1/mappings", MAIN, mapping("main-made"))
        assert st == 201, (st, doc)
        st, text = call(base, "GET", "/api/v1/metrics", monitor)
        assert st == 200 and "ser2net_up 1" in text
        with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
            audit = fh.read()
        assert "\tapi_mapping_create\td-made (live)\tapi-token:deploy" in audit, audit[-600:]
        assert "\tapi_mapping_create\tmain-made (live)\tapi-token\n" in audit, audit[-600:]
        print("tokens: viewer reads (MQTT password masked), operator and the main token write; "
              "the audit log names the token; metrics for any token  OK")

        st, doc = call(base, "GET", "/api/v1/status", OLD)
        assert st == 401 and doc == {"error": "unauthorized", "detail": "API token expired"}, doc
        print("an expired token -> 401 'API token expired'  OK")

        # ---- Settings: last use shown, bad forms refused ----
        st, _, page = admin.get("/settings")
        assert "monitor" in page and "deploy" in page and "api-token:NAME" in page
        assert '<span class="tag">expired</span>' in page, "the expired token is marked"
        used = re.findall(r"last used: (\d{4}-\d\d-\d\d \d\d:\d\d|—)", page)
        assert len(used) == 4 and used.count("—") == 1, used  # main, old (never), monitor, deploy
        assert "last_used" not in json.dumps(srv.saved_config()), "last use is kept in memory only"
        before = srv.saved_config()
        for fields, want in (({"name": "bad name", "role": "viewer"}, "A token name is 1-64"),
                             ({"name": "", "role": "viewer"}, "A token name is 1-64"),
                             ({"name": "MONITOR", "role": "viewer"}, "named &#39;MONITOR&#39; already"),
                             ({"name": "x", "role": "admin"}, "Invalid role."),
                             ({"name": "x", "role": "viewer", "expires_days": "-1"}, "Enter 0"),
                             ({"name": "x", "role": "viewer", "expires_days": "9999"}, "Enter 0"),
                             ({"name": "x", "role": "viewer", "expires_days": "1.5"}, "Enter 0")):
            st, _, page = admin.post("/settings/api-tokens", fields)
            assert st == 400 and want in page and "s2n_" not in page, (fields, want)
            # refused: the form keeps what was sent
            assert f'name="name" value="{html.escape(fields["name"])}"' in page, fields
        assert srv.saved_config() == before
        print("settings: a bad or taken name, another role, a bad expiry are refused  OK")

        # ---- revoke one: the others keep working ----
        mon_id = next(t["id"] for t in before["api_tokens"] if t["name"] == "monitor")
        page = admin.get("/settings")[2]   # each revoke asks first; so does the first token's
        assert ("data-confirm=\"Revoke the token “monitor”? Everything that uses it gets 401; "
                "the other tokens keep working.\"") in page
        assert "Revoke the REST API token? Everything that uses it gets 401; the other tokens " \
            "keep working." in page, "named tokens there: the REST API stays on"
        st, _, page = admin.post("/settings/api-tokens/revoke", {"id": mon_id})
        assert st == 200 and "API token &#39;monitor&#39; revoked." in page, page[:300]
        assert call(base, "GET", "/api/v1/status", monitor)[0] == 401
        assert call(base, "GET", "/api/v1/status", deploy)[0] == 200
        assert call(base, "GET", "/api/v1/status", MAIN)[0] == 200
        st, _, page = admin.post("/settings/api-tokens/revoke", {"id": mon_id})
        assert "No such token" in page
        print("revoke: that token stops, the others keep working  OK")

        # ---- restore: tokens kept unless the accounts are restored ----
        backups = sorted(n for n in os.listdir(os.path.join(srv.data, "backups"))
                         if n.startswith("config-"))   # (not authors.json)
        first = backups[0]   # from before any named token was created here
        st, _, page = admin.post("/settings/backups/restore", {"name": first})
        assert st == 200 and "Restored" in page, page[:300]
        assert call(base, "GET", "/api/v1/status", deploy)[0] == 200, "a restore brought tokens back"
        st, _, page = admin.get(f"/settings?restore={first}")
        assert "The other REST API tokens as they were then: old" in page, "preview names them"
        st, _, page = admin.post("/settings/backups/restore", {"name": first, "accounts": "on"})
        assert st == 200 and "Restored" in page
        assert call(base, "GET", "/api/v1/status", deploy)[0] == 401
        assert [t["name"] for t in srv.saved_config()["api_tokens"]] == ["old"]
        print("restore: named tokens kept; with the accounts, the backup's tokens  OK")

        # ---- the main token revoked: the named ones still work; none left: not configured
        admin = Browser(base)
        admin.login("admin", "tokenpass1")
        st, _, page = admin.post("/settings/api-token/revoke", {})
        assert st == 200 and "The other tokens keep working." in page, page[:400]
        assert call(base, "GET", "/api/v1/status", MAIN)[0] == 401
        assert call(base, "GET", "/api/v1/status", OLD)[1]["detail"] == "API token expired"
        old_id = srv.saved_config()["api_tokens"][0]["id"]
        admin.post("/settings/api-tokens/revoke", {"id": old_id})
        st, doc = call(base, "GET", "/api/v1/status", OLD)
        assert st == 401 and doc == {"error": "api_token_not_configured"}, doc
        assert "api_tokens" not in srv.saved_config(), "no named token: the key is left out"
        print("main token revoked: named tokens still work; no token at all: "
              "api_token_not_configured  OK")


def test_personal_tokens():
    import types

    from ser2netweb.config import PersonalToken
    from ser2netweb.web import auth

    def token(tid, name, raw, role, user, source="local"):
        return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
                "created": 1.0, "expires": 0.0, "user": user, "source": source}

    users = [{"username": "op", "role": "operator", "password_hash": "x", "pwd_version": 1},
             {"username": "view", "role": "viewer", "password_hash": "x", "pwd_version": 1},
             {"username": "dir", "role": "admin", "source": "ldap"}]
    cfg = AppConfig.from_dict({"users": users, "personal_tokens": [
        token("00000000000000b1", "laptop", "s2n_p-op", "admin", "op"),
        token("00000000000000b2", "script", "s2n_p-view", "operator", "view"),
        token("00000000000000b3", "dirtok", "s2n_p-dir", "admin", "dir", "ldap"),
        token("00000000000000b4", "orphan", "s2n_p-orphan", "viewer", "nobody"),
        token("00000000000000b5", "laptop", "s2n_p-twice", "viewer", "op"),
        {"name": "broken"}]})
    assert [t.name for t in cfg.personal_tokens] == ["laptop", "script", "dirtok"]
    notes = " | ".join(cfg.load_notes)
    assert "no longer exist" in notes and "two tokens named" in notes and "#6" in notes, notes
    out = cfg.to_dict()["personal_tokens"]
    assert set(out[0]) == {"id", "name", "sha256", "role", "created", "expires", "user",
                           "source"}, out[0]
    assert AppConfig.from_dict(cfg.to_dict()).to_dict() == cfg.to_dict()
    assert "personal_tokens" not in AppConfig.from_dict({"users": users}).to_dict()
    laptop = auth.find_api_token(cfg, "s2n_p-op")
    assert isinstance(laptop, PersonalToken) and laptop.audit_label == "op (token:laptop)"
    assert auth.acting_token(cfg, laptop).role == "operator", "capped by the account"
    assert auth.acting_token(cfg, auth.find_api_token(cfg, "s2n_p-view")).role == "viewer"
    noted: list = []
    state = types.SimpleNamespace(api_auth_failures=types.SimpleNamespace(
        note=lambda *a, **k: noted.append(a)), api_token_used={})

    class Conn:
        def __init__(self, raw: str) -> None:
            self.headers = {"authorization": f"Bearer {raw}"}
            self.client = types.SimpleNamespace(host="127.0.0.1")

    cfg.ldap.enabled = False   # its accounts can't sign in: nor act with a token
    refusal, tok = auth.check_api_token(Conn("s2n_p-dir"), cfg, state, "GET /x", write=False)
    assert refusal.status == 401 and "account" in refusal.body["detail"], refusal.body
    assert tok.name == "dirtok" and "its account can't sign in" in noted[-1][3], noted
    cfg.ldap.enabled = True
    refusal, tok = auth.check_api_token(Conn("s2n_p-dir"), cfg, state, "POST /x", write=True)
    assert refusal is None and tok.role == "admin" and tok.id in state.api_token_used
    refusal, _tok = auth.check_api_token(Conn("s2n_p-view"), cfg, state, "POST /x", write=True)
    assert refusal.status == 403 and refusal.body["error"] == "forbidden", refusal.body
    cfg.users = [u for u in cfg.users if u.username != "op"]
    assert [t.name for t in cfg.prune_personal_tokens()] == ["laptop"]
    assert auth.find_api_token(cfg, "s2n_p-op") is None
    # taking an account out of the backups takes its tokens too
    from ser2netweb.config import _drop_backup_account
    doc = cfg.to_dict()
    assert _drop_backup_account(doc, "view") and [t["user"] for t in doc[
        "personal_tokens"]] == ["dir"]
    assert _drop_backup_account(doc, "dir") and "personal_tokens" not in doc
    print("personal tokens: kept as written (orphans and doubles dropped at load with a "
          "note), act with the lower role, refused while LDAP is off, read-only for a "
          "viewer account, gone with their account  OK")


def test_personal_tokens_switch_config():
    import types

    from ser2netweb.config import ConfigError
    from ser2netweb.web import auth

    users = [{"username": "op", "role": "operator", "password_hash": "x", "pwd_version": 1}]
    tokens = [{"id": "00000000000000c1", "name": "laptop", "sha256": hash_token("s2n_sw-op"),
               "role": "operator", "created": 1.0, "expires": 0.0, "user": "op",
               "source": "local"}]
    # a config.json from before the switch (3.2 / 3.3): on, and saved without the key
    old = {"users": users, "personal_tokens": tokens}
    cfg = AppConfig.from_dict(json.loads(json.dumps(old)))
    assert cfg.personal_tokens_enabled is True and not cfg.load_notes, cfg.load_notes
    assert "personal_tokens_enabled" not in cfg.to_dict()
    laptop = auth.find_api_token(cfg, "s2n_sw-op")
    assert auth.acting_token(cfg, laptop).role == "operator"
    # off: written as false; the tokens are kept and come back as they were
    cfg.personal_tokens_enabled = False
    cfg.validate()
    out = json.loads(json.dumps(cfg.to_dict()))
    assert out["personal_tokens_enabled"] is False and out["personal_tokens"] == tokens, out
    again = AppConfig.from_dict(out)
    assert again.personal_tokens_enabled is False and not again.load_notes, again.load_notes
    assert again.to_dict() == cfg.to_dict()
    assert auth.find_api_token(again, "s2n_sw-op") is not None, "kept, still found"
    assert auth.acting_token(again, auth.find_api_token(again, "s2n_sw-op")) is None
    noted: list = []
    state = types.SimpleNamespace(api_auth_failures=types.SimpleNamespace(
        note=lambda *a, **k: noted.append(a)), api_token_used={})

    class Conn:
        def __init__(self, raw: str) -> None:
            self.headers = {"authorization": f"Bearer {raw}"}
            self.client = types.SimpleNamespace(host="127.0.0.1")

    refusal, tok = auth.check_api_token(Conn("s2n_sw-op"), again, state, "GET /x", write=False)
    assert refusal.status == 401 and refusal.body == {
        "error": "unauthorized", "detail": "personal access tokens are switched off"}, \
        refusal.body
    assert tok.name == "laptop" and noted[-1][3] == "GET /x: personal access tokens are " \
        "switched off" and not state.api_token_used, noted
    from ser2netweb.web.routes.can_stream import access_holds  # (an open CAN stream's check)
    holds = functools.partial(access_holds, types.SimpleNamespace(config=again),
                              types.SimpleNamespace(role="operator"), ("token", "s2n_sw-op"))
    assert holds({}) is False
    # an admin's named token is no personal one: it keeps working
    again.api_tokens = AppConfig.from_dict({"api_tokens": [
        {"name": "mon", "sha256": hash_token("s2n_sw-named"), "role": "viewer"}]}).api_tokens
    refusal, tok = auth.check_api_token(Conn("s2n_sw-named"), again, state, "GET /x", write=False)
    assert refusal is None and tok.name == "mon", refusal and refusal.body
    again.personal_tokens_enabled = True
    refusal, tok = auth.check_api_token(Conn("s2n_sw-op"), again, state, "GET /x", write=False)
    assert refusal is None and tok.role == "operator", refusal and refusal.body
    assert holds({}) is True
    # only JSON true is on (an odd value switches them off, with a note); validate() takes
    # true or false only
    for raw in ("true", 1, None):
        odd = AppConfig.from_dict({**old, "personal_tokens_enabled": raw})
        assert odd.personal_tokens_enabled is False, raw
        assert raw is None or any("personal_tokens_enabled" in n for n in odd.load_notes), \
            odd.load_notes
    cfg.personal_tokens_enabled = "yes"
    try:
        cfg.validate()
    except ConfigError as e:
        assert "personal_tokens_enabled must be true or false" in str(e), e
    else:
        raise AssertionError("validate() took a switch that is not true or false")
    # a part of its own: with an admin UI setting start-up tolerated though validate()
    # refuses it (a certificate without its key), the switch is still saved, either way,
    # and the broken setting is left as it was
    broken = AppConfig.from_dict({**old, "admin_ui": {"tls_cert": "/etc/ssl/gw.pem"}})
    assert any("TLS certificate and key" in p for p in broken.tolerate_problems())
    for on in (False, True):
        broken.personal_tokens_enabled = on
        still = broken.validate_for_save()
        assert set(still) == {"admin_ui"}, still
    broken.admin_ui.tls_key = ""
    broken.admin_ui.tls_cert = "/etc/ssl/other.pem"   # (a change to the broken part: refused)
    try:
        broken.validate_for_save()
    except ConfigError as e:
        assert "TLS certificate and key" in str(e), e
    else:
        raise AssertionError("a change to the tolerated admin UI part was taken")
    print("personal tokens switch: an older config loads with them on (no key written); "
          "off is written as false and keeps the tokens, which are refused (401 'personal "
          "access tokens are switched off'), named tokens not; only true is on; saved while "
          "start-up tolerates a broken admin UI setting  OK")


def test_personal_tokens_switch():
    raw = "s2n_switch-op-personal"
    config = {"users": [{"username": "admin", "password_hash": hash_password("tokenpass1"),
                         "role": "admin", "pwd_version": 1},
                        {"username": "op", "password_hash": hash_password("tokenpass2"),
                         "role": "operator", "pwd_version": 1}],
              "api_token_hash": hash_token(MAIN), "api_token_role": "viewer",
              "personal_tokens": [{"id": "00000000000000d1", "name": "laptop",
                                   "sha256": hash_token(raw), "role": "operator",
                                   "created": 1.0, "expires": 0.0, "user": "op",
                                   "source": "local"}],
              "mappings": [],
              # (its page tells how a client connects: with an access token)
              "can_buses": [{"id": "cccc0000d1", "name": "bench", "enabled": False,
                             "adapter": {"backend": "sim", "channel": "bench"}}]}
    with Server(config) as srv:
        base = srv.base
        assert call(base, "GET", "/api/v1/status", raw)[0] == 200
        assert "personal_tokens_enabled" not in srv.saved_config(), "on: no key written"
        admin, op = Browser(base), Browser(base)
        admin.login("admin", "tokenpass1")
        op.login("op", "tokenpass2")
        page = admin.get("/settings")[2]
        assert 'action="/settings/access-tokens/enabled"' in page and re.search(
            r'name="personal_tokens_enabled" checked', page), "the admin's switch, on"
        page = op.get("/settings")[2]
        assert "access-tokens/enabled" not in page, "the switch is an admin's"
        assert 'action="/settings/access-tokens" class="authform"' in page
        assert "switched access tokens off" not in page
        st, _h, page = op.get("/can/cccc0000d1")
        assert st == 200 and 'id="connect-tokens"' in page and "connect-tokens-off" not in page
        st, _h, _page = op.post("/settings/access-tokens/enabled", {})
        assert st == 403 and srv.saved_config().get("personal_tokens_enabled", True), st

        # ---- off: kept, refused, none made; the page says so ----
        st, _h, page = admin.post("/settings/access-tokens/enabled", {})
        assert st == 200 and admin.redirected == "/settings#access-tokens", st
        assert "Saved: access tokens are switched off." in page, page[:400]
        saved = srv.saved_config()
        assert saved["personal_tokens_enabled"] is False and [
            t["name"] for t in saved["personal_tokens"]] == ["laptop"], saved
        st, doc = call(base, "GET", "/api/v1/status", raw)
        assert st == 401 and doc == {"error": "unauthorized",
                                     "detail": "personal access tokens are switched off"}, doc
        assert call(base, "GET", "/api/v1/status", MAIN)[0] == 200, "the REST API token works"
        page = op.get("/settings")[2]
        assert "An admin has switched access tokens off" in page and "laptop" in page
        assert 'action="/settings/access-tokens" class="authform"' not in page, "no new one"
        st, _h, page = op.post("/settings/access-tokens", {"name": "cli", "role": "viewer"})
        assert st == 400 and "An admin has switched access tokens off: no new one can be " \
            "made." in page and "s2n_" not in page, (st, page[:300])
        assert srv.saved_config() == saved
        page = admin.get("/settings")[2]
        assert not re.search(r'name="personal_tokens_enabled" checked', page)
        st, _h, page = op.get("/can/cccc0000d1")  # (a client needs an admin's token now)
        assert st == 200 and 'id="connect-tokens-off"' in page and \
            "only a token an admin issues" in page, page[-3000:]
        # (the same again: nothing changes, nothing more audited)
        assert admin.post("/settings/access-tokens/enabled", {})[0] == 200

        # ---- on again: the same tokens work ----
        st, _h, page = admin.post("/settings/access-tokens/enabled",
                                  {"personal_tokens_enabled": "on"})
        assert st == 200 and "Saved: accounts can make and use access tokens." in page
        assert "personal_tokens_enabled" not in srv.saved_config()
        assert call(base, "GET", "/api/v1/status", raw)[0] == 200
        assert "connect-tokens-off" not in op.get("/can/cccc0000d1")[2]
        with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as fh:
            audit = fh.read()
        assert audit.count("\taccess_tokens_switch\t") == 2 and \
            "\taccess_tokens_switch\toff\tadmin" in audit and \
            "\taccess_tokens_switch\ton\tadmin" in audit, audit[-800:]
        with open(os.path.join(srv.data, "all.log"), encoding="utf-8") as fh:
            log = fh.read()
        assert "personal access tokens switched off (1 kept, refused until switched on " \
            "again)" in log, log[-800:]
        # a backup from while they were off: the switch goes with the accounts and
        # credentials, so its preview names it among those, and only a restore of them
        # takes it from the backup
        store = ConfigStore(srv.config_path)
        off = next(n for n in store.backup_names()
                   if json.loads(store.read_backup(n)).get("personal_tokens_enabled") is False)
        page = admin.get(f"/settings?restore={off}")[2]
        line = "<li>Access tokens: enabled → disabled</li>"
        assert page.count(line) == 1 and page.index(line) > page.index('name="accounts"'), \
            page[-3000:]
        st, _h, page = admin.post("/settings/backups/restore", {"name": off})
        assert st == 200 and "Restored" in page, page[:300]
        assert "personal_tokens_enabled" not in srv.saved_config()
        assert call(base, "GET", "/api/v1/status", raw)[0] == 200, "still on"
        st, _h, page = admin.post("/settings/backups/restore", {"name": off, "accounts": "on"})
        assert st == 200 and "Restored" in page, page[:300]
        assert srv.saved_config()["personal_tokens_enabled"] is False
        st, doc = call(base, "GET", "/api/v1/status", raw)
        assert st == 401 and doc["detail"] == "personal access tokens are switched off", doc
    print("Settings -> Access tokens: an admin switches every account's tokens off (kept, "
          "refused with 401, none made, the page and a CAN bus's say so; audited) and on "
          "again (the same tokens work); not an operator; a restore takes the switch only "
          "with the accounts, and its preview names it there  OK")


def main():
    test_config()
    test_personal_tokens()
    test_personal_tokens_switch_config()
    test_tokens()
    test_personal_tokens_switch()
    print("\nPASS: named REST API tokens")


if __name__ == "__main__":
    main()
