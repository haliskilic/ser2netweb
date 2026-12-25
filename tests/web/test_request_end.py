"""What holds when a request's body ends, and what a page's scripts get back.

  * a state-changing request whose head arrived with a good session or token, and whose body
    ends after the account was deleted, demoted or signed out (everyone, that session) or
    the token revoked: nothing is done, and the answer is that of a request without one;
    one whose account changed nothing goes on; open access that was switched off, too;
  * a script's call with an old CSRF token (a sign-in in another tab renewed it) is refused
    with the current one in X-CSRF-Token; one of another site gets none;
  * the access tokens of a directory account whose groups give no role any more are
    suspended until a sign-in gives one again; a file without the key loads as before;
  * a new password set by an admin or the command line isn't held up by the wrong ones tried
    before, nor a name by another spelling a directory takes for it;
  * the answer to Web UI access is in the page's language on any port;
  * GET /mappings and the import accept what they did (an import with the admin UI's own
    TLS key or a serial port in use is refused, one next to the CAN buses it replaces isn't,
    planned outside the event loop), and an import records its CAN buses' changes;
  * an unknown REST path or method is answered with JSON; a restore names what a shorter
    retention period of the backup deletes.

Run: python3 tests/web/test_request_end.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import types
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._asgi import App, header

from ser2netweb import importer
from ser2netweb.config import AppConfig, MappingConfig, PersonalToken, User
from ser2netweb.web import auth
from ser2netweb.web.routes import ops

PW = "a-long-password-1"
HASH = auth.hash_password(PW)
CSRF = "csrf-token-of-this-browser"


def _config(**over) -> dict:
    return {"users": [{"username": n, "password_hash": HASH, "role": "admin", "pwd_version": 1}
                      for n in ("owner", "mallory")],
            "api_tokens": [{"id": "a" * 16, "name": "t", "role": "operator",
                            "sha256": auth.hash_token("s2n_tok")}], **over}


def _cookies(a: App, name: str = "") -> str:
    cfg = a.state.config
    jar = f"{auth.CSRF_COOKIE}={CSRF}"
    if name:
        token = auth.issue_session(cfg.secret_key, 600, name, cfg.get_user(name).pwd_version)
        jar += f"; {auth.SESSION_COOKIE}={token}"
    return jar


def _held(a: App, method: str, path: str, body: bytes, ctype: str, headers: dict, meanwhile):
    """A request whose body ends only after `meanwhile(state)`: (status, headers, text)."""
    async def run():
        hdrs = [(b"host", b"127.0.0.1:8080"), (b"content-type", ctype.encode()),
                (b"content-length", str(len(body)).encode())]
        hdrs += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                 "http_version": "1.1", "method": method, "scheme": "http", "path": path,
                 "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": hdrs, "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}
        step, done, out = [0], asyncio.Event(), {"status": 0, "headers": [], "body": b""}

        async def receive():
            step[0] += 1
            if step[0] == 1:
                return {"type": "http.request", "body": body[:5], "more_body": True}
            if step[0] == 2:
                await meanwhile(a.state)
                return {"type": "http.request", "body": body[5:], "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
                out["headers"] = [(k.decode().lower(), v.decode()) for k, v in msg["headers"]]
            else:
                out["body"] += msg.get("body", b"")
                if not msg.get("more_body"):
                    done.set()
        await asyncio.wait_for(a.app(scope, receive, send), 60)
        return out["status"], out["headers"], out["body"].decode()
    return a.loop.run_until_complete(run())


def test_held_form():
    async def nothing(_state):
        pass

    async def deleted(state):
        async with state.edit_config():
            state.config.users = [u for u in state.config.users if u.username != "mallory"]

    async def demoted(state):
        async with state.edit_config():
            u = state.config.get_user("mallory")
            u.role, u.pwd_version = "viewer", u.pwd_version + 1

    async def everyone(state):
        async with state.edit_config():
            state.config.secret_key = "f" * 64
    form = urllib.parse.urlencode({"_csrf": CSRF, "username": "spare", "password": PW,
                                   "password2": PW, "role": "admin"}).encode()
    for meanwhile, done in ((nothing, True), (deleted, False), (demoted, False),
                            (everyone, False)):
        with App(_config()) as a:
            st, h, _b = _held(a, "POST", "/settings/users", form,
                              "application/x-www-form-urlencoded",
                              {"Cookie": _cookies(a, "mallory")}, meanwhile)
            made = a.state.config.get_user("spare") is not None
            assert made is done, (meanwhile.__name__, st)
            assert st == 303 and (done or header(h, "location") == "/login"), (st, h)
    print("a form held back until its account is gone: nothing is done  OK")


def test_held_api():
    async def revoked(state):
        async with state.edit_config():
            state.config.api_tokens.clear()

    async def viewer(state):
        async with state.edit_config():
            state.config.api_tokens[0].role = "viewer"
    body = b'{"name": "new", "serial": {"port": "/dev/none"}, "network": {"port": 45990}}'
    for meanwhile, want in ((revoked, 401), (viewer, 403)):
        with App(_config()) as a:
            st, h, text = _held(a, "POST", "/api/v1/mappings", body, "application/json",
                                {"Authorization": "Bearer s2n_tok"}, meanwhile)
            assert st == want and "error" in text and not a.state.config.mappings, (st, text)
            assert header(h, "content-type") == "application/json", h
    print("a REST call whose token was revoked meanwhile: refused, nothing done  OK")


def test_open_access_ends():
    async def login_on(state):
        async with state.edit_config():
            state.config.admin_ui.require_login = True
    form = urllib.parse.urlencode({"_csrf": CSRF, "pools": "p 45991"}).encode()
    with App(_config(admin_ui={"require_login": False, "anonymous_role": "operator"})) as a:
        st, h, _b = _held(a, "POST", "/settings/pools", form,
                          "application/x-www-form-urlencoded", {"Cookie": _cookies(a)}, login_on)
        assert st == 303 and header(h, "location") == "/login", (st, h)
        assert not a.state.config.pools
    print("open access switched off meanwhile: refused  OK")


def test_csrf_header():
    with App(_config()) as a:
        jar = {"Cookie": _cookies(a, "owner")}
        st, h, _b = a.call("POST", "/api/can/buses", json_body={},
                           headers={**jar, "X-CSRF-Token": "old"})
        assert st == 403 and header(h, "x-csrf-token") == CSRF, (st, h)
        st, h, _b = a.call("POST", "/api/can/buses", json_body={},
                           headers={**jar, "X-CSRF-Token": CSRF})
        assert header(h, "x-csrf-token") is None, h
        st, h, _b = a.call("POST", "/api/can/buses", json_body={}, headers={
            **jar, "X-CSRF-Token": "old", "Origin": "http://other.example"})
        assert st == 403 and header(h, "x-csrf-token") is None, (st, h)
    print("a script's old CSRF token: the refusal brings the current one  OK")


def test_suspended_tokens():
    cfg = AppConfig(users=[User("root", "x", "admin"), User("erin", "", "admin", source="ldap")])
    cfg.ldap.enabled = True
    cfg.personal_tokens = [PersonalToken(id="b" * 16, name="t", sha256="c" * 64, role="admin",
                                         user="erin", source="ldap")]
    assert "no_role" not in cfg.to_dict()["users"][1]
    token, erin = cfg.personal_tokens[0], cfg.users[1]
    assert auth.acting_token(cfg, token).role == "admin"
    erin.no_role = True
    again = AppConfig.from_dict(cfg.to_dict())
    assert again.users[1].no_role and auth.acting_token(again, again.personal_tokens[0]) is None
    assert auth.acting_token(cfg, token) is None and cfg.personal_tokens == [token]
    cfg.upsert_external_user("erin", "viewer", "ldap")
    assert auth.acting_token(cfg, token).role == "viewer" and not erin.no_role
    print("tokens of an account without a role: suspended until it has one again  OK")


def test_limits_of_a_name():
    with App(_config()) as a:
        lim = a.state.name_limiter
        for _ in range(lim.max_attempts):
            lim.record_failure("jdoe")
        assert lim.blocked("ｊｄｏｅ") and lim.blocked("JDOÉ") and not lim.blocked("jdoe2")
        for _ in range(lim.max_attempts):
            lim.record_failure("mallory")
        form = {"_csrf": CSRF, "username": "mallory", "password": PW + "x", "password2": PW + "x"}
        st, _h, _b = a.call("POST", "/settings/users/password", fields=form,
                            headers={"Cookie": _cookies(a, "owner")})
        assert st == 303 and not lim.blocked("mallory"), st
        for _ in range(lim.max_attempts):
            lim.record_failure("owner")
        ok, why = a.loop.run_until_complete(a.state._apply_account_request(
            {"action": "set_password", "username": "owner", "password_hash": HASH}))
        assert ok and not lim.blocked("owner"), why
    print("a new password isn't held up by the old one's failures; spellings count as one  OK")


def test_language_on_another_port():
    with App(_config()) as a:
        port = "127.0.0.1:8081"
        cfg = a.state.config
        tag = "_8081"
        _st, h, _b = a.call("GET", "/lang/tr", host=port)
        lang = next(v.split(";")[0] for k, v in h if k == "set-cookie" and "lang" in v)
        tag = lang.split("=")[0].removeprefix("ser2net_lang")
        token = auth.issue_session(cfg.secret_key, 600, "owner", 1)
        jar = (f"{lang}; {auth.CSRF_COOKIE}{tag}={CSRF}; {auth.SESSION_COOKIE}{tag}={token}")
        st, h, _b = a.call("POST", "/settings/access", host=port, headers={"Cookie": jar}, fields={
            "_csrf": CSRF, "require_login": "on", "anonymous_role": "viewer"})
        assert st == 303, st
        st, _h, page = a.call("GET", header(h, "location").split("#")[0], host=port,
                              headers={"Cookie": jar})
        assert st == 200 and "Login is required again" not in page, "the answer is in English"
        assert "yeniden" in page
    print("Web UI access answers in the page's language on port 8081  OK")


def test_import_checks():
    bus = {"id": "c1", "name": "can", "adapter": {"backend": "sim", "channel": "sim0"}, "enabled": False,
           "services": {"slcan": {"enabled": True, "port": 3333}}}
    with App(_config(can_buses=[bus])) as a:
        state, seen = a.state, []
        real = importer.plan_rows

        def plan_rows(*args, **kwargs):
            seen.append(threading.current_thread() is threading.main_thread())
            return real(*args, **kwargs)
        importer.plan_rows = plan_rows
        try:
            plan = importer.parse_mappings_file(json.dumps({
                "mappings": [{"name": "line", "serial": {"port": "/dev/none"}, "enabled": False,
                              "network": {"port": 3333}}],
                "can_buses": [{**bus, "services": {"slcan": {"enabled": False, "port": 3333}}}]
            }).encode())
            _rows, problem = a.loop.run_until_complete(ops.import_preview(state, plan, "replace"))
            assert problem is None, problem
            events: list[tuple] = []
            record = ops.bus_event
            ops.bus_event = lambda _s, bid, what, user="", **d: events.append((bid, what, d))
            try:
                a.loop.run_until_complete(ops.import_mappings(state, plan, "replace", "me"))
            finally:
                ops.bus_event = record
            assert events == [("c1", "live-change", {"change": "changed", "via": "import",
                                                     "sections": ["services"]})], events
        finally:
            importer.plan_rows = real
        assert seen and not any(seen), "planned on the event loop"
        # an edit's refusals: the admin UI's own key
        state.config.admin_ui.tls_cert = state.config.admin_ui.tls_key = __file__
        m = MappingConfig.from_dict({"name": "t", "serial": {"port": "/dev/none"}, "network": {
            "port": 4555, "tls": True, "tls_cert": __file__, "tls_key": __file__}})
        assert "admin UI's own key" in ops.import_conflict(state.config, [m], [m])
    print("an import is checked as an edit is, next to its own CAN buses, off the loop  OK")


def test_capture_during_a_save():
    m = {"id": "m1", "name": "a", "serial": {"port": "/dev/none"}, "enabled": False,
         "network": {"port": 4556}}
    with App(_config(mappings=[m])) as a:
        real = ops.check_content_rules

        async def slow(_m, _stored=None):   # (a capture is started while the save is checked)
            async with a.state.edit_config():
                a.state.config.mappings[0].options.trace_until = 9e9
            return set()
        ops.check_content_rules = slow
        try:
            ok, why, _s = a.loop.run_until_complete(ops.save_mapping_from_form(
                a.state, types.MappingProxyType({
                    "id": "m1", "name": "b", "kind": "net", "serial_port": "/dev/none",
                    "network_mode": "server", "network_port": "4556"})))
        finally:
            ops.check_content_rules = real
        got = a.state.config.mappings[0]
        assert ok and got.name == "b" and got.options.trace_until == 9e9, (why, got.options)
    print("a timed capture started while a save is checked stays  OK")


def test_rest_refusals():
    auth_header = {"Authorization": "Bearer s2n_tok"}
    m = {"id": "m1", "name": "a", "serial": {"port": "/dev/none"}, "enabled": False,
         "network": {"port": 4556}}
    with App(_config(mappings=[m])) as a:
        st, h, text = a.call("GET", "/api/v1/nope", headers=auth_header)
        assert st == 404 and json.loads(text) == {"error": "not_found"}, (st, text)
        st, h, text = a.call("PUT", "/api/v1/mappings", headers=auth_header, json_body={})
        assert st == 405 and json.loads(text) == {"error": "method_not_allowed"}, (st, text)
        assert {"GET", "POST"} <= set(header(h, "allow").split(", ")), h
        st, _h, text = a.call("GET", "/api/nope", headers={"Cookie": _cookies(a, "owner")})
        assert st == 404 and text == "Not Found", (st, text)
        st, _h, text = a.call("POST", "/api/v1/history/m-m1/replay", raw_body=b'{"k": "\\ud83d"}',
                              headers={**auth_header, "Content-Type": "application/json"})
        assert st == 400 and json.loads(text)["error"] == "validation", (st, text)
    print("REST: 404 and 405 are JSON, Allow names every method, a refused body's reason  OK")


def test_restore_names_a_shorter_period():
    from ser2netweb.web.routes import settings
    cur, backup = AppConfig(), AppConfig(trace_max_age_days=7, log_max_age_days=1)
    said = settings._restore_preview("config-20260101T000000Z.json", cur, backup, None)
    assert any("trace files not written for 7 days" in n and "older than 1 day;" not in n
               and "older than 1 day." in n for n in said["notes"]), said["notes"]
    assert any("never → 7 days" in s for s in said["settings"]), said["settings"]
    assert not settings._shorter_retention(backup, cur)
    assert not settings._shorter_retention(backup, AppConfig(trace_max_age_days=9,
                                                             log_max_age_days=1))
    print("a restore that brings a shorter retention period says what it deletes  OK")


def main():
    test_rest_refusals()
    test_restore_names_a_shorter_period()
    test_held_form()
    test_held_api()
    test_open_access_ends()
    test_csrf_header()
    test_suspended_tokens()
    test_limits_of_a_name()
    test_language_on_another_port()
    test_import_checks()
    test_capture_during_a_save()
    print("\nPASS: the end of a request, tokens, limits and imports")


if __name__ == "__main__":
    main()
