"""Making and looking after assistant tokens: Settings → Assistant tokens and
/api/v1/assistant-tokens (web/routes/assistant_tokens.py), on a real server.

  * the form: an operator's token for chosen lines and rights, shown once beside the MCP
    client's configuration, which names an environment variable; a refused form comes back filled in; names of lines are escaped;
  * who may what: one's own; an admin sees all, pauses and revokes another's but doesn't change
    it, and an admin's pause isn't its account's to end; viewers nothing; tokens of no account
    are an admin's to make;
  * a change: lines and rights are new, the end times stay unless they are given;
  * the switch and the days without a sign-in, for device and ordinary access tokens;
  * the audit log names lines and rights; config.json has the hash only;
  * REST: an admin token makes ones of no account, an operator's personal token its account's
    (ending no later than itself); other tokens and assistant tokens nothing;
  * a restore: the preview names each token with its lines and rights, without the accounts the
    tokens stay as they are, and a deleted line that comes back isn't theirs again.

Run: python3 tests/web/test_assistant_token_admin.py
"""
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, free_port

from ser2netweb.config import ConfigStore
from ser2netweb.web.auth import hash_password, hash_token

PW = "assistant-token-pass-1"
M1, M2, BUS = "aaaaaaaaaaa1", "aaaaaaaaaaa2", "bbbbbbbbbbb1"
RAW = {n: f"s2n_{n}-" + "z" * 24 for n in ("admin", "operator", "mine", "short", "fleet")}
DAY = 86400


def config():
    now, pw = time.time(), hash_password(PW)

    def token(n, name, **kw):
        return {"id": f"{n:016x}", "name": name, "sha256": hash_token(RAW[name]),
                "created": now, "expires": 0, **kw}
    return {
        "users": [{"username": u, "password_hash": pw, "role": r} for u, r in (
            ("admin", "admin"), ("op", "operator"), ("eve", "operator"), ("vic", "viewer"))],
        "admin_ui": {"mcp": True},
        "api_token_hash": hash_token(RAW["admin"]), "api_token_role": "admin",
        "api_tokens": [token(1, "operator", role="operator")],
        "personal_tokens": [token(2, "mine", role="operator", user="op", source="local"),
                            token(3, "short", role="operator", user="op", source="local",
                                  expires=now + 5 * DAY)],
        "scoped_api_tokens": [token(4, "fleet", scopes=["fleet-update"])],
        "mappings": [{"id": mid, "name": name, "enabled": False, "kind": "net",
                      "serial": {"port": f"/dev/ser2net-{mid}"},
                      "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()}}
                     for mid, name in ((M1, "Board <b>one</b>"), (M2, "Neighbour"))],
        "can_buses": [{"id": BUS, "name": "Bench", "enabled": False,
                       "adapter": {"backend": "sim", "channel": "bench"}}]}


def rest(srv, token, method, path, body=None, tags=None, **headers):
    """(status, answer); its ETag is put into `tags`."""
    req = urllib.request.Request(srv.base + "/api/v1" + path, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        **{k.replace("_", "-"): v for k, v in headers.items()}},
        data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if tags is not None:
                tags.append(r.headers["ETag"])
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


class Person:
    """A signed-in browser: get() and post() give (status, page)."""

    def __init__(self, srv, name):
        self.browser = Browser(srv.base)
        self.browser.login(name, PW)

    def get(self, path):
        st, headers, page = self.browser.get(path)
        if st == 303:   # (to the section it belongs to, with what went wrong)
            assert headers["Location"] == "/settings#assistant-tokens", headers["Location"]
            st, _headers, page = self.browser.get("/settings")
        return st, page

    def post(self, path, fields):
        st, _headers, page = self.browser.post(path, fields)
        return st, page

    def change(self, path, fields):
        """Open a token's form and send it like that."""
        found = re.search(r'name="revision" value="([0-9a-f]+)"', self.get(path)[1])
        return self.post(path, {"revision": found.group(1) if found else "", **fields})


def form(**kw):
    return {"name": "bench", "line": [f"m-{M1}", f"c-{BUS}"], "right_read": "free",
            "right_send": "free", "right_control": "ask", "right_run": "no", "right_restart": "no",
            "expires_days": "30", "act_hours": "", **kw}


def shown_token(page):
    return re.search(r"s2n_[A-Za-z0-9_\-]{30,}", page).group(0)


def audit(srv):
    with open(os.path.join(srv.data, "audit.log"), encoding="utf-8") as f:
        return f.read()


def test_form(srv, op):
    st, page = op.get("/settings/assistant-tokens/new")
    assert st == 200 and "Board &lt;b&gt;one&lt;/b&gt;" in page and "<b>one" not in page, st
    assert f'value="m-{M1}"' in page and 'name="owner"' not in page
    for wrong, why in ((form(line=[]), "Choose at least one line"),
                       (form(right_read="no", right_send="no", right_control="no"), "may do"),
                       (form(name="a b"), "A token name is"), (form(expires_days="-1"), "number"),
                       (form(act_hours="x"), "hours"), (form(line=["m-nosuch"]), "No such line"),
                       (form(line=["m-../x"]), "No such line"),
                       (form(owner="nobody"), "Only an admin")):
        st, page = op.post("/settings/assistant-tokens/new", wrong)
        assert st == 400 and why in page, (wrong, st, re.findall(r'role="alert".*', page))
        if wrong["line"] == form()["line"]:
            assert re.search(rf'value="m-{M1}" checked', page), "the form came back empty"
    assert not srv.saved_config().get("assistant_tokens")
    st, page = op.post("/settings/assistant-tokens/new", form())
    assert st == 200 and "New assistant token &#39;bench&#39;" in page, (st, page[:300])
    raw = shown_token(page)
    snippet = re.search(r'id="device-mcp-config">(.*?)</code>', page, re.S).group(1)
    assert "Bearer ${SER2NETWEB_TOKEN}" in snippet and "/mcp" in snippet, snippet
    assert page.count(raw) == 1, "the token stands once, not in the settings to copy"
    assert "Board &lt;b&gt;one&lt;/b&gt;" in page and "asks first" in page
    assert "write ${env:SER2NETWEB_TOKEN} instead of ${SER2NETWEB_TOKEN}" in page
    assert raw not in op.get("/settings")[1], "shown twice"
    (t,) = srv.saved_config()["assistant_tokens"]
    assert t["sha256"] == hash_token(raw) and raw not in json.dumps(srv.saved_config())
    assert t["lines"] == [f"m-{M1}", f"c-{BUS}"] and t["user"] == "op", t
    assert t["rights"] == {"read": "free", "send": "free", "control": "ask"}, t
    assert 29.9 * DAY < t["expires"] - time.time() < 30.1 * DAY and not t["act_until"], t
    st, got = rest(srv, raw, "GET", "/info")
    assert st == 200 and got["caller"]["assistant_token"]["name"] == "bench", (st, got)
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 200
    assert rest(srv, raw, "GET", f"/mappings/{M2}")[0] == 403
    assert "assistant_token_create" in audit(srv)
    line = next(x for x in audit(srv).splitlines() if "assistant_token_create" in x)
    for part in ("bench: read, send, control (asks)", f"(m-{M1})", "Bench", f"(c-{BUS})", "until"):
        assert part in line, (part, line)
    st, page = op.post("/settings/assistant-tokens/new", form(name="BENCH"))
    assert st == 400 and "named &#39;BENCH&#39; already" in page, st
    print("form: chosen lines and rights, shown once with its snippet, refused filled in  OK")
    return t["id"], raw


def test_who(srv, admin, op, eve, vic, tid, raw):
    page = "/settings/assistant-tokens/" + tid
    for path in ("/settings/assistant-tokens/new", page):
        assert vic.get(path)[0] == 403
        assert vic.post(path, form())[0] == 403
    assert 'id="assistant-tokens"' not in vic.get("/settings")[1]
    # another operator: it isn't there
    assert "bench" not in eve.get("/settings")[1]
    for path, fields in ((page, form()), (page + "/pause", {"on": "1"}), (page + "/revoke", {})):
        st, body = eve.post(path, fields)
        assert "No such token" in body, (path, st)
    assert "No such token" in eve.get(page)[1]
    assert rest(srv, raw, "GET", "/info")[0] == 200
    # an admin: sees, pauses, revokes, doesn't change
    st, body = admin.get("/settings")
    assert "bench" in body and page + '"' not in body and page + "/pause" in body
    assert "No such token" in admin.get(page)[1]
    st, body = admin.post(page, form(line=[f"m-{M2}"]))
    assert "Only its account" in body, st
    st, body = admin.post(page + "/pause", {"on": "1"})
    assert "is paused" in body, st
    assert rest(srv, raw, "GET", "/info") == (403, {
        "error": "paused", "detail": "a person paused this assistant token"})
    st, body = op.get("/settings")
    assert "Let it go on" not in body
    st, body = op.post(page + "/pause", {"on": "0"})
    assert "An admin paused this token" in body and rest(srv, raw, "GET", "/info")[0] == 403
    # both paused it: it goes on once both say so
    op.post(page + "/pause", {"on": "1"})
    st, body = admin.post(page + "/pause", {"on": "0"})
    assert "stays paused by its account" in body, st
    assert "Its account paused this token" in admin.post(page + "/pause", {"on": "0"})[1]
    assert rest(srv, raw, "GET", "/info")[0] == 403
    assert "works again" in op.post(page + "/pause", {"on": "0"})[1]
    assert rest(srv, raw, "GET", "/info")[0] == 200
    log = audit(srv)
    assert all(w in log for w in ("assistant_token_pause", "assistant_token_resume", "op's bench"))
    # without a CSRF token nothing goes
    st, body = op.post(page + "/revoke", {"_csrf": "x"})
    assert st == 403 and rest(srv, raw, "GET", "/info")[0] == 200, st
    print("who: one's own; an admin sees, pauses and revokes, doesn't change  OK")


def test_change(srv, op, tid, raw):
    page = "/settings/assistant-tokens/" + tid
    before = srv.saved_config()["assistant_tokens"][0]
    st, body = op.get(page)
    assert st == 200 and re.search(rf'value="m-{M1}" checked', body) and re.search(
        r'name="right_control" value="ask" checked', body), st
    st, body = op.change(page, form(line=[f"m-{M2}"], right_send="no", right_control="no",
                                    expires_days="", act_hours="2"))
    assert "saved" in body, st
    t = srv.saved_config()["assistant_tokens"][0]
    assert t["lines"] == [f"m-{M2}"] and t["rights"] == {"read": "free"}, t
    assert t["expires"] == before["expires"] and 0 < t["act_until"] - time.time() <= 7200, t
    assert t["sha256"] == before["sha256"] and t["name"] == "bench"
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 403
    assert rest(srv, raw, "GET", f"/mappings/{M2}")[0] == 200
    line = [x for x in audit(srv).splitlines() if "assistant_token_edit" in x][-1]
    assert "(was read, send, control (asks); on Board" in line and "acts until" in line, line
    op.change(page, form(all_lines="1", line=[], expires_days="0", act_hours="0"))
    t = srv.saved_config()["assistant_tokens"][0]
    assert t["lines"] == ["*"] and not t["expires"] and not t["act_until"], t
    assert "on all lines" in op.get("/settings")[1]
    op.change(page, form(expires_days=""))
    # a token that acts reads, too: said so, nothing saved (the form's script sees to it before)
    before = srv.saved_config()["assistant_tokens"][0]
    for who, path, fields in ((op, page, form(right_read="no", expires_days="")),
                              (op, "/settings/assistant-tokens/new",
                               form(name="deaf", right_read="no", right_send="no"))):
        st, body = who.change(path, fields) if path == page else who.post(path, fields)
        assert st == 400 and "needs “Read” too" in body, st
        assert re.search(r'name="right_read" value="no" checked', body), "filled in as it was sent"
        # ... for the token as it was then: sent again, it is checked against that one
        assert ('name="revision"' in body) is (path == page)
    st, body = op.post("/settings/assistant-tokens/new", form(name="deaf", expires_days=""))
    assert st == 400 and "Enter 0 (never)" in body, st   # (left empty is no "never")
    assert srv.saved_config()["assistant_tokens"] == [before]
    print("change: lines and rights are new, an empty end time stays  OK")


def test_stale_form(srv, op, tid):
    """A form that was opened before somebody else's change doesn't undo that one."""
    page = "/settings/assistant-tokens/" + tid
    other = Person(srv, "op")
    old = re.search(r'name="revision" value="([0-9a-f]+)"', op.get(page)[1]).group(1)
    assert "saved" in other.change(page, form(line=[f"m-{M2}"], right_send="no",
                                              right_control="no", expires_days=""))[1]
    before = srv.saved_config()["assistant_tokens"][0]
    assert before["lines"] == [f"m-{M2}"] and before["rights"] == {"read": "free"}, before
    for fields in ({"revision": old}, {"revision": ""}, {}):
        st, body = op.post(page, form(expires_days="", **fields))
        assert st == 409 and "Somebody changed this token meanwhile" in body, st
        assert srv.saved_config()["assistant_tokens"][0] == before
        # (as it is now, not as it was sent)
        assert re.search(rf'value="m-{M2}" checked', body) and not re.search(
            rf'value="m-{M1}" checked', body)
        assert re.search(r'name="right_send" value="no" checked', body), body[:200]
    now = re.search(r'name="revision" value="([0-9a-f]+)"', body).group(1)
    assert now != old
    # a pause is nothing the form shows: it stays, and stops nobody from saving
    op.post(page + "/pause", {"on": "1"})
    assert "saved" in op.post(page, form(expires_days="", revision=now))[1]
    t = srv.saved_config()["assistant_tokens"][0]
    assert t["paused_by"] == ["owner"] and t["rights"]["send"] == "free", t
    op.post(page + "/pause", {"on": "0"})
    op.change(page, form(all_lines="1", line=[], expires_days="0", act_hours="0"))
    op.change(page, form(expires_days=""))
    print("form: opened before another change, it shows that one and saves nothing  OK")


def test_switch(srv, admin, op, raw):
    st, _body = op.post("/settings/assistant-tokens/options", {"assistant_token_idle_days": "5"})
    assert st == 403
    st, body = admin.post("/settings/assistant-tokens/options", {"assistant_token_idle_days": "5"})
    assert "switched off" in body, st
    cfg = srv.saved_config()
    assert cfg["assistant_tokens_enabled"] is False and cfg["assistant_token_idle_days"] == 5
    assert rest(srv, raw, "GET", "/info")[0] == 401
    st, body = op.post("/settings/assistant-tokens/new", form(name="two"))
    assert st == 400 and "switched assistant tokens off" in body, st
    assert rest(srv, RAW["mine"], "POST", "/assistant-tokens", {
        "name": "x", "lines": "*", "rights": {"read": "free"}})[0] == 409
    admin.post("/settings/assistant-tokens/options", {"assistant_tokens_enabled": "on",
                                                   "assistant_token_idle_days": "0.5"})
    assert srv.saved_config()["assistant_token_idle_days"] == 1   # (not "never")
    for bad in ("-1", "99999", "x"):
        body = admin.post("/settings/assistant-tokens/options", {
            "assistant_tokens_enabled": "on", "assistant_token_idle_days": bad})[1]
        assert "Enter 0 (never)" in body, bad
    admin.post("/settings/assistant-tokens/options", {"assistant_tokens_enabled": "on",
                                                   "assistant_token_idle_days": "30"})
    cfg = srv.saved_config()
    assert "assistant_tokens_enabled" not in cfg and "assistant_token_idle_days" not in cfg
    assert rest(srv, raw, "GET", "/info")[0] == 200
    # ordinary access tokens: the days are in their switch's form; one without the field (a
    # page opened before) leaves them
    admin.post("/settings/access-tokens/enabled", {"personal_tokens_enabled": "on",
                                                   "personal_token_idle_days": "90"})
    assert srv.saved_config()["personal_token_idle_days"] == 90
    admin.post("/settings/access-tokens/enabled", {"personal_tokens_enabled": "on"})
    assert srv.saved_config()["personal_token_idle_days"] == 90
    admin.post("/settings/access-tokens/enabled", {"personal_tokens_enabled": "on",
                                                   "personal_token_idle_days": "0"})
    assert "assistant_tokens_switch" in audit(srv) and "access_tokens_idle_days" in audit(srv)
    print("the switch and the days without a sign-in  OK")


def test_rest(srv, raw):
    new = {"name": "rig", "lines": [f"m-{M1}"], "rights": {"read": "free", "run": "free",
                                                           "send": "no"}}
    for who in (RAW["operator"], RAW["fleet"], raw):
        for method, path, body in (("GET", "/assistant-tokens", None),
                                   ("POST", "/assistant-tokens", new),
                                   ("PATCH", "/assistant-tokens/" + "0" * 16, {"paused": True}),
                                   ("DELETE", "/assistant-tokens/" + "0" * 16, None)):
            assert rest(srv, who, method, path, body)[0] == 403, (who, method)
    st, rig = rest(srv, RAW["admin"], "POST", "/assistant-tokens", new)
    assert st == 201 and rig["account"] is None and rig["works"] is True, (st, rig)
    assert rig["rights"] == {"read": "free", "send": "no", "control": "no", "run": "free",
                             "restart": "no"} and rig["lines"][0]["line"] == f"m-{M1}", rig
    assert 29 * DAY < rig["expires"] - time.time() < 31 * DAY, rig
    assert rest(srv, rig["token"], "GET", "/info")[0] == 200
    st, own = rest(srv, RAW["mine"], "POST", "/assistant-tokens", {**new, "expires_days": 0})
    assert st == 201 and own["account"] == "op" and own["expires"] is None, (st, own)
    # (what a token that ends makes, ends with it)
    st, less = rest(srv, RAW["short"], "POST", "/assistant-tokens", {**new, "name": "less",
                                                                  "expires_days": 0})
    assert st == 201 and less["expires"] - time.time() < 5 * DAY, (st, less)
    st, got = rest(srv, RAW["short"], "PATCH", f"/assistant-tokens/{less['id']}",
                   {"expires_days": 300})
    assert st == 200 and got["expires"] - time.time() < 5 * DAY, (st, got)
    assert rest(srv, RAW["mine"], "POST", "/assistant-tokens", {**new, "name": "n",
                                                             "account": False})[0] == 403
    mine = rest(srv, RAW["mine"], "GET", "/assistant-tokens")[1]["assistant_tokens"]
    names = [t["name"] for t in mine]
    assert names == ["bench", "rig", "less"], names
    st, everything = rest(srv, RAW["admin"], "GET", "/assistant-tokens")
    assert len(everything["assistant_tokens"]) == 4 and "sha256" not in json.dumps(everything) \
        and '"token"' not in json.dumps(everything), everything
    for body, status in (({**new, "name": "rig"}, 409), ({**new, "name": "q", "lines": []}, 400),
                         ({**new, "name": "q", "lines": ["m-nosuch"]}, 400),
                         ({**new, "name": "q", "lines": [1]}, 400),
                         ({**new, "name": "q", "rights": {"read": "ask"}}, 400),
                         ({**new, "name": "q", "rights": {"admin": "free"}}, 400),
                         ({**new, "name": "q", "rights": {"send": "no"}}, 400),
                         ({**new, "name": "q", "rights": {"send": "ask"}}, 400),
                         ({**new, "name": "q", "rights": {"read": "no", "run": "free"}}, 400),
                         ({**new, "name": "q", "rights": {"send": ["free"]}}, 400),
                         ({**new, "name": "q", "expires_days": "9"}, 400),
                         ({**new, "name": "q", "act_hours": -1}, 400),
                         ({**new, "name": "q", "account": "op"}, 400),
                         ({**new, "name": "q", "role": "admin"}, 400), ({"name": "q"}, 400)):
        st, got = rest(srv, RAW["admin"], "POST", "/assistant-tokens", body)
        assert st == status, (body, st, got)
    path = f"/assistant-tokens/{own['id']}"
    assert rest(srv, RAW["admin"], "PATCH", path, {"lines": "*"})[0] == 403   # (not the admin's)
    st, got = rest(srv, RAW["admin"], "PATCH", path, {"paused": True})
    assert st == 200 and got["paused_by"] == ["admin"] and not got["works"], (st, got)
    assert rest(srv, RAW["mine"], "PATCH", path, {"paused": False})[0] == 403
    assert rest(srv, RAW["admin"], "PATCH", path, {"paused": False})[1]["works"] is True
    st, got = rest(srv, RAW["mine"], "PATCH", path, {"lines": "*", "rights": {"read": "free",
                                                                         "restart": "ask"},
                                                     "act_hours": 1})
    assert st == 200 and got["lines"] == "*" and got["rights"]["run"] == "no" \
        and got["act_until"], (st, got)
    # all of it or nothing: what is refused changes nothing, whatever else was asked with it
    def saved():
        return next(t for t in srv.saved_config()["assistant_tokens"] if t["id"] == own["id"])
    before = saved()
    for body in ({"paused": True, "lines": ["m-nosuch"]}, {"paused": True, "act_hours": -1},
                 {"lines": [f"m-{M1}"], "rights": {"send": "free"}},
                 {"lines": [f"m-{M1}"], "expires_days": 1e9}):
        st, got = rest(srv, RAW["mine"], "PATCH", path, body)
        assert st == 400 and saved() == before, (body, st, got)
    assert rest(srv, RAW["admin"], "PATCH", path, {"paused": True, "lines": "*"})[0] == 403
    assert saved() == before
    assert rest(srv, RAW["admin"], "PATCH", path, {"paused": True})[0] == 200
    before = saved()
    assert rest(srv, RAW["mine"], "PATCH", path, {
        "paused": False, "rights": {"read": "free", "send": "free"}})[0] == 403
    assert saved() == before
    assert rest(srv, RAW["admin"], "PATCH", path, {"paused": False})[0] == 200
    # both at once: one edit, and the audit log has both
    n = len(audit(srv).splitlines())
    st, got = rest(srv, RAW["mine"], "PATCH", path, {"paused": True, "act_hours": 2})
    assert st == 200 and got["paused"] and got["act_until"], (st, got)
    said = "\n".join(audit(srv).splitlines()[n:])
    assert "assistant_token_edit" in said and "assistant_token_pause" in said, said
    assert rest(srv, RAW["mine"], "PATCH", path, {"paused": False})[0] == 200
    # If-Match: only the token as it was read
    tags: list = []
    rest(srv, RAW["mine"], "GET", path, tags=tags)
    st, got = rest(srv, RAW["mine"], "PATCH", path, {"act_hours": 3}, tags=tags,
                   If_Match=f'"x", {tags[0]}')
    assert st == 200 and tags[1] != tags[0], (st, got, tags)
    st, got = rest(srv, RAW["mine"], "PATCH", path, {"act_hours": 0}, If_Match=tags[0])
    assert st == 412 and got["error"] == "precondition_failed", (st, got)
    assert rest(srv, RAW["mine"], "DELETE", path, If_Match=tags[0])[0] == 412
    assert saved()["act_until"]
    for tag in ("*", tags[1]):
        assert rest(srv, RAW["mine"], "PATCH", path, {"lines": "*"}, If_Match=tag)[0] == 200
    for body in ({}, {"lines": None}, {"name": "x"}, {"paused": 1}, []):
        assert rest(srv, RAW["mine"], "PATCH", path, body)[0] == 400, body
    path = f"/assistant-tokens/{rig['id']}"
    for method in ("GET", "PATCH", "DELETE"):   # (another's: as one that isn't there)
        gone = rest(srv, RAW["mine"], method, path, {"paused": True})
        assert gone == rest(srv, RAW["mine"], method, "/assistant-tokens/" + "0" * 16,
                            {"paused": True}) and gone[0] == 404, (method, gone)
    assert rest(srv, RAW["admin"], "DELETE", path)[0] == 200
    assert rest(srv, rig["token"], "GET", "/info")[0] == 401
    for t in (own, less):
        assert rest(srv, RAW["mine"], "DELETE", f"/assistant-tokens/{t['id']}")[0] == 200
    print("REST: an admin token's and an operator's own, nobody else's; every refusal  OK")


def test_made_with(srv, admin, op):
    """What an access token makes goes with it, and rests with it."""
    page = op.post("/settings/access-tokens", {"name": "robot", "role": "operator",
                                               "expires_days": "3"})[1]
    maker = shown_token(page)
    new = {"lines": "*", "rights": {"read": "free"}, "expires_days": 1}
    made = [rest(srv, maker, "POST", "/assistant-tokens", {"name": n, **new})[1]
            for n in ("one", "two")]
    assert all(t["made_with"] == "robot" for t in made), made
    keys = [t["token"] for t in made]
    ids = [t["id"] for t in made]
    assert [rest(srv, k, "GET", "/info")[0] for k in keys] == [200, 200]
    st, page = op.get("/settings")
    assert "Made with the access token “robot”" in page
    assert "2 assistant tokens made with it are revoked too." in page
    # a person gives it more time: no more than the access token has
    form_page = "/settings/assistant-tokens/" + ids[0]
    assert "Made with the access token “robot”" in op.get(form_page)[1]
    op.change(form_page, form(all_lines="1", line=[], expires_days="300"))
    kept = {t["id"]: t for t in srv.saved_config()["assistant_tokens"]}
    assert 2.9 * DAY < kept[ids[0]]["expires"] - time.time() <= 3 * DAY, kept[ids[0]]
    # access tokens are switched off: they rest, and are back with them
    admin.post("/settings/access-tokens/enabled", {})
    st, got = rest(srv, keys[0], "GET", "/info")
    assert st == 401 and "switched off" in got["detail"], (st, got)
    assert "resting" in op.get("/settings")[1]
    admin.post("/settings/access-tokens/enabled", {"personal_tokens_enabled": "on"})
    assert rest(srv, keys[0], "GET", "/info")[0] == 200
    # it is revoked: both go, nobody else's
    others = {t["id"] for t in srv.saved_config()["assistant_tokens"]} - set(ids)
    mid = next(t["id"] for t in srv.saved_config()["personal_tokens"] if t["name"] == "robot")
    st, page = op.post("/settings/access-tokens/revoke", {"id": mid})
    assert "2 assistant tokens made with it were revoked too." in page, st
    assert [rest(srv, k, "GET", "/info")[0] for k in keys] == [401, 401]
    assert {t["id"] for t in srv.saved_config()["assistant_tokens"]} == others and others
    said = [x for x in audit(srv).splitlines() if "assistant_token_revoke" in x
            and "the access token op (token:robot), which was revoked" in x]
    assert len(said) == 2 and "op's one: " in said[0], said
    print("made with an access token: ends, rests and goes with it, the audit log says why  OK")


def test_main_token():
    """What the main REST API token makes goes when it is replaced or revoked: said before."""
    with Server(config()) as srv:
        admin, op = Person(srv, "admin"), Person(srv, "op")
        new = {"lines": "*", "rights": {"read": "free"}, "expires_days": 0}
        for name in ("one", "two"):
            st, made = rest(srv, RAW["admin"], "POST", "/assistant-tokens", {**new, "name": name})
            assert st == 201 and made["made_with"] == "api-token", made
        st, page = admin.get("/settings")
        assert page.count("Made with the REST API token: it goes when that one is replaced or "
                          "revoked.") == 2
        assert "until it is given the new one. 2 assistant tokens made with it are revoked too." \
            in page and page.count("2 assistant tokens made with it are revoked too.") == 2
        assert "Made with the REST API token" in admin.get(
            f"/settings/assistant-tokens/{made['id']}")[1]
        assert "Made with" not in op.get("/settings")[1]
        # another role: the same token
        admin.post("/settings/api-token/role", {"api_token_role": "operator"})
        assert rest(srv, made["token"], "GET", "/info")[0] == 200
        admin.post("/settings/api-token/role", {"api_token_role": "viewer"})
        assert rest(srv, made["token"], "GET", "/info")[0] == 401
        assert "only reads now" in admin.get("/settings")[1]
        admin.post("/settings/api-token/role", {"api_token_role": "admin"})
        assert rest(srv, made["token"], "GET", "/info")[0] == 200
        st, page = admin.post("/settings/api-token", {"api_token_role": "admin"})
        assert "2 assistant tokens made with the one before were revoked." in page, st
        main = shown_token(page)
        assert rest(srv, made["token"], "GET", "/info")[0] == 401
        assert not srv.saved_config().get("assistant_tokens")
        st, made = rest(srv, main, "POST", "/assistant-tokens", {**new, "name": "one"})
        assert st == 201, made
        st, page = admin.post("/settings/api-token/revoke", {})
        assert "1 assistant token made with it was revoked too." in page, st
        assert rest(srv, made["token"], "GET", "/info")[0] == 401
        assert audit(srv).count("the API token api-token, which was replaced or revoked") == 3
    print("made with the main API token: goes when it is replaced or revoked  OK")


def test_role(srv, admin, tid, raw):
    """The account's role goes down: its tokens do nothing, an access token of its makes none."""
    admin.post("/settings/users/op/role", {"role": "viewer"})
    st, got = rest(srv, raw, "GET", "/info")
    assert st == 401 and rest(srv, RAW["mine"], "GET", "/info")[0] == 200, (st, got)
    for method, path in (("GET", "/assistant-tokens"), ("POST", "/assistant-tokens"),
                         ("PATCH", "/assistant-tokens/" + tid),
                         ("DELETE", "/assistant-tokens/" + tid)):
        assert rest(srv, RAW["mine"], method, path, {})[0] == 403, method
    op = Person(srv, "op")
    assert 'id="assistant-tokens"' not in op.get("/settings")[1]
    assert op.get("/settings/assistant-tokens/" + tid)[0] == 403
    assert "suspended" in admin.get("/settings")[1]
    admin.post("/settings/users/op/role", {"role": "operator"})
    assert rest(srv, raw, "GET", "/info")[0] == 200
    print("an account that is no operator any more: its tokens wait  OK")


def test_restore(srv, admin, op, tid, raw):
    op.change("/settings/assistant-tokens/" + tid, form(line=[f"m-{M1}"], expires_days=""))
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 200
    kept = "config-20000101T000000Z.json"
    backup = os.path.join(ConfigStore(srv.config_path).backup_dir, kept)
    shutil.copy(srv.config_path, backup)
    shutil.copy(backup, backup + ".copy")   # (the oldest goes first, once there are 50)
    # the board is deleted for good: the token loses it, and says so
    assert rest(srv, RAW["admin"], "DELETE", f"/mappings/{M1}")[0] in (200, 204)
    assert rest(srv, RAW["admin"], "POST", "/live-changes/save-default", {})[0] == 200
    (t,) = srv.saved_config()["assistant_tokens"]
    assert t["lines"] == [] and t["gone"] == [f"m-{M1}"], t
    assert "1 line was deleted" in op.get("/settings")[1]
    # ... comes back without the accounts: the tokens are as they are now
    st, page = admin.get("/settings?restore=" + kept)
    assert st == 200 and "Assistant token as it was then: bench (op): Read, Send, " in page, st
    assert "Board &lt;b&gt;one&lt;/b&gt;" in page and "(asks first)" in page
    st, page = admin.post("/settings/backups/restore", {"name": kept})
    assert st == 200 and rest(srv, RAW["admin"], "GET", f"/mappings/{M1}")[0] == 200, st
    (t,) = srv.saved_config()["assistant_tokens"]
    assert t["lines"] == [], t
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 403
    # ... with them (the preview said so): as they were then, but for a pause of today's
    assert "stay paused" not in admin.get("/settings?restore=" + kept)[1]
    admin.post("/settings/assistant-tokens/" + tid + "/pause", {"on": "1"})
    assert "Assistant tokens that stay paused, though they weren’t then: bench" in admin.get(
        "/settings?restore=" + kept)[1]
    st, page = admin.post("/settings/backups/restore", {"name": kept, "accounts": "on"})
    assert "Assistant token as it was then: bench (op)" in page, st
    (t,) = srv.saved_config()["assistant_tokens"]
    assert t["lines"] == [f"m-{M1}"] and t["paused_by"] == ["admin"], t
    assert rest(srv, raw, "GET", "/info")[1]["error"] == "paused"
    admin.post("/settings/assistant-tokens/" + tid + "/pause", {"on": "0"})
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 200
    op = Person(srv, "op")   # (the restore signed everybody else out)
    assert rest(srv, RAW["admin"], "DELETE", f"/mappings/{M1}")[0] in (200, 204)
    assert rest(srv, RAW["admin"], "POST", "/live-changes/save-default", {})[0] == 200
    shutil.copy(backup + ".copy", backup)
    admin.post("/settings/backups/restore", {"name": kept})
    assert rest(srv, RAW["admin"], "GET", f"/mappings/{M1}")[0] == 200
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 403
    # a person gives it the line again
    op.change("/settings/assistant-tokens/" + tid, form(line=[f"m-{M1}"], expires_days=""))
    assert rest(srv, raw, "GET", f"/mappings/{M1}")[0] == 200
    assert "gone" not in srv.saved_config()["assistant_tokens"][0]
    # a copy is another line
    st, copy = rest(srv, RAW["admin"], "GET", f"/mappings/{M1}")
    copy.update(id=M1, name="Copy", network={**copy["network"], "port": free_port()},
                serial={**copy["serial"], "port": "/dev/ser2net-copy"})
    st, made = rest(srv, RAW["admin"], "POST", "/mappings", copy)
    assert st == 201 and made["id"] != M1, (st, made)
    assert rest(srv, raw, "GET", f"/mappings/{made['id']}")[0] == 403
    # an account that is deleted takes its tokens along
    st, body = admin.post("/settings/users/op/delete", {})
    assert not srv.saved_config().get("assistant_tokens"), st
    assert rest(srv, raw, "GET", "/info")[0] == 401
    print("restore: named with lines and rights; a line that comes back isn't theirs  OK")


def test_odd_times():
    """Times in config.json that no calendar has: a page says so, and opens."""
    cfg = config()
    many = [{"id": f"{n:08x}", "name": f"Line {n}", "enabled": False, "kind": "net",
             "serial": {"port": f"/dev/ser2net-n{n}"},
             "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": free_port()}}
            for n in range(7)]
    cfg["mappings"] += many
    token = {"created": 1e17, "expires": 1e18, "act_until": 1e300, "user": "op",
             "source": "local", "rights": {"read": "free"}}
    cfg["assistant_tokens"] = [
        {**token, "id": "0" * 15 + "a", "name": "late", "sha256": "a" * 64, "lines": ["*"]},
        {**token, "id": "0" * 15 + "b", "name": "wide", "sha256": "b" * 64, "expires": 1.798e12,
         "lines": [f"m-{m['id']}" for m in many]}]
    for key in ("personal_tokens", "api_tokens"):
        for t in cfg[key]:
            t.update(expires=1e18, created=1e17)
    with Server(cfg) as srv:
        for name in ("op", "admin"):
            who = Person(srv, name)
            st, page = who.get("/settings")
            assert st == 200 and page.count("after the year 9999") >= 4, (name, st)
            # the lines after the fourth: to be opened, not a tooltip
            more = re.search(r'<details class="more-lines"[^>]*><summary>and 3 more</summary>'
                             r'<ul>(.*?)</ul>', page, re.S)
            assert re.findall(r"<li>(.*?)</li>", more.group(1)) == ["Line 4", "Line 5", "Line 6"]
        page = "/settings/assistant-tokens/" + "0" * 15 + "a"
        op = Person(srv, "op")
        assert "after the year 9999" in op.get(page)[1]
        assert "saved" in op.change(page, form(line=[f"m-{M1}"], expires_days=""))[1]
        assert "after the year 9999" in audit(srv)
        assert rest(srv, RAW["admin"], "GET", "/assistant-tokens")[0] == 200
    print("times after the year 9999 are said in words; more than four lines to open  OK")


def main():
    with Server(config()) as srv:
        admin, op, eve, vic = (Person(srv, name) for name in ("admin", "op", "eve", "vic"))
        tid, raw = test_form(srv, op)
        test_who(srv, admin, op, eve, vic, tid, raw)
        test_change(srv, op, tid, raw)
        test_stale_form(srv, op, tid)
        test_switch(srv, admin, op, raw)
        test_rest(srv, raw)
        test_made_with(srv, admin, op)
        test_role(srv, admin, tid, raw)
        test_restore(srv, admin, Person(srv, "op"), tid, raw)
    test_main_token()
    test_odd_times()
    print("PASS: assistant tokens on the pages, over REST and in a restore")


if __name__ == "__main__":
    main()
