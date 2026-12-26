"""Settings forms that must do what their page says (in this process: tests/_asgi.App).

  * a form saved while config.json is being reloaded (its objects are replaced): the login
    requirement, the proxies, the instance name, the sign-in notice, the request log, the
    admin TLS and the account's own password are changed in the configuration in use and in
    config.json; a password someone else changed meanwhile is refused;
  * the mappings export: the CAN buses, with their MQTT passwords, are in an admin's only,
    and its audit record counts their secrets;
  * the restore preview names every LDAP / OIDC setting that changes (secrets only as
    changed), the session lifetime and the installs other nodes' admins ask for;
  * SSO: allowed domains and required claims are checked when saved, a page without them
    keeps them, "Sign out all SSO accounts but mine" spares the account that saves;
  * admin TLS by path refuses a mapping's certificate and key, as the upload does; the
    pair already stored stays accepted;
  * "Save and send a test" with nowhere to send to says so;
  * a certificate can't be generated because tls/ can't be made: the reason, not a 500;
  * Settings and the mapping form are rendered (and their templates compiled) off the event
    loop, with the server's own templates; so is the audit log's CSV made.

Run: python3 tests/web/test_settings_edits.py
"""
from __future__ import annotations

import asyncio
import dataclasses
import html
import json
import os
import re
import sys
import tempfile
import threading
import urllib.parse
from unittest import mock

import jinja2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header

from ser2netweb import reload
from ser2netweb.config import AppConfig
from ser2netweb.web import auth, selfsigned
from ser2netweb.web.routes import forms
from ser2netweb.web.routes import settings as settings_routes

PW = "settings-edits-1"
HASH = auth.hash_password(PW)
CSRF = "csrf-settings-edits"
USERS = [{"username": "admin", "password_hash": HASH, "role": "admin"},
         {"username": "op", "password_hash": HASH, "role": "operator"}]


class Ui:
    """A signed-in browser of one account; `username` None: a visitor (open access)."""

    def __init__(self, a: App, username: str | None = "admin") -> None:
        self.a, self.cookie = a, f"ser2net_csrf={CSRF}"
        if username is not None:
            u = a.state.config.get_user(username)
            token = auth.issue_session(a.state.config.secret_key, 3600, username, u.pwd_version)
            self.cookie += f"; ser2net_session={token}"

    def request(self, method: str, path: str, fields: dict | None = None):
        """The request as a coroutine: (status, headers, body)."""
        body, headers = None, {"Cookie": self.cookie, "X-CSRF-Token": CSRF}
        if fields is not None:
            body = urllib.parse.urlencode({"_csrf": CSRF, **fields}, doseq=True).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        return self.a._call(method, path, None, headers, "127.0.0.1", "127.0.0.1:8080", None, body)

    def post(self, path: str, fields: dict):
        st, h, body = self.a.loop.run_until_complete(self.request("POST", path, fields))
        return st, h, html.unescape(body)

    def get(self, path: str):
        st, h, body = self.a.loop.run_until_complete(self.request("GET", path))
        return st, h, html.unescape(body)


def start(a: App) -> None:
    a.loop.run_until_complete(a.state.write_config())


def on_disk(a: App) -> dict:
    with open(a.state.store.path, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------- while a reload runs
def test_saved_while_reloading() -> None:
    new = "a-new-password-1"
    ui_part = "admin_ui"
    cases = [
        ("/settings/access", {"require_login": "on", "anonymous_role": "viewer"},
         lambda c, d: (c.admin_ui.require_login, d[ui_part]["require_login"]), (True, True)),
        ("/settings/proxy", {"public_url": "", "trusted_proxies": "10.1.2.3"},
         lambda c, d: (c.admin_ui.trusted_proxies, d[ui_part]["trusted_proxies"]),
         (["10.1.2.3"], ["10.1.2.3"])),
        ("/settings/node-name", {"node_name": "gw-north"},
         lambda c, d: (c.admin_ui.node_name, d[ui_part]["node_name"]), ("gw-north", "gw-north")),
        ("/settings/login-notice", {"login_notice": "Authorised use only"},
         lambda c, d: (c.admin_ui.login_notice, d[ui_part]["login_notice"]),
         ("Authorised use only", "Authorised use only")),
        ("/settings/request-log", {"request_log": "off"},
         lambda c, d: (c.admin_ui.request_log, d[ui_part]["request_log"]), ("off", "off")),
        ("/settings/mcp", {"mcp": "on"},
         lambda c, d: (c.admin_ui.mcp, d[ui_part]["mcp"]), (True, True)),
        ("/settings/tls", {"tls_cert": "", "tls_key": "", "hsts_max_age": "600"},
         lambda c, d: (c.admin_ui.hsts_max_age, d[ui_part]["hsts_max_age"]), (600, 600)),
        ("/settings/password", {"current": PW, "password": new, "password2": new},
         lambda c, d: (auth.verify_password(new, c.get_user("admin").password_hash),
                       auth.verify_password(PW, d["users"][0]["password_hash"])), (True, False)),
    ]
    for path, fields, stored, want in cases:
        with App({"users": USERS, "admin_ui": {"require_login": False,
                                               "anonymous_role": "admin"}}) as a:
            start(a)
            doc = {**on_disk(a), "log_max_age_days": 30}   # edited by a tool, then reloaded
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            ui, lock, was = Ui(a), a.state.config_lock, a.state.config.admin_ui

            async def both() -> list:
                reload = asyncio.ensure_future(ui.request("POST", "/settings/config/reload", {}))
                while not lock.locked() and not reload.done():   # it reads the file
                    await asyncio.sleep(0)
                return await asyncio.gather(reload, ui.request("POST", path, fields))

            answers = [r[0] for r in a.loop.run_until_complete(asyncio.wait_for(both(), 60))]
            assert answers == [303, 303], (path, answers)
            assert a.state.config.admin_ui is not was, "the reload replaced the objects"
            assert a.state.config.log_max_age_days == 30, "the reload's change is in use"
            got = stored(a.state.config, on_disk(a))
            assert got == want, (path, got)
    print(f"{len(cases)} Settings forms saved while config.json is reloaded: stored, in use and "
          "in config.json  OK")


def test_password_changed_meanwhile() -> None:
    other = auth.hash_password("set-by-an-admin-1")
    with App({"users": USERS}) as a:
        start(a)
        ui, run = Ui(a, "op"), a.state.password_work.run

        async def slow(fn, *args):
            out = await run(fn, *args)
            if fn is auth.hash_password:   # an admin sets another password in this moment
                async with a.state.edit_config():
                    a.state.config.get_user("op").password_hash = other
            return out

        with mock.patch.object(a.state.password_work, "run", slow):
            st, _h, body = ui.post("/settings/password", {
                "current": PW, "password": "my-own-new-1", "password2": "my-own-new-1"})
        assert st == 400 and "Your account changed meanwhile" in body, st
        assert a.state.config.get_user("op").password_hash == other
    print("own password: refused when it was changed by someone else meanwhile  OK")


# ---------------------------------------------------------------- the export
def test_export_can_buses() -> None:
    bus = {"id": "b1", "name": "lab", "enabled": False,
           "mqtt": {"host": "broker.example", "password": "CAN-PW-1",
                    "client_key_password": "CAN-KEY-PW-1"}}
    with App({"users": USERS, "can_buses": [bus],
              "admin_ui": {"require_login": False, "anonymous_role": "operator"}}) as a:
        start(a)
        for who in ("op", None):
            st, _h, body = Ui(a, who).get("/settings/config/export")
            assert st == 200 and "CAN-" not in body and "can_buses" not in json.loads(body), who
        records: list = []
        with mock.patch.object(a.state, "audit", lambda *r, **k: records.append(r)):
            st, _h, body = Ui(a).get("/settings/config/export")
        mqtt = json.loads(body)["can_buses"][0]["mqtt"]
        assert (mqtt["password"], mqtt["client_key_password"]) == ("CAN-PW-1", "CAN-KEY-PW-1")
        assert "1 CAN buses" in records[0][2] and "1 with a stored password" in records[0][2], \
            records
        said = "An admin’s export also holds the CAN buses"
        assert said in Ui(a).get("/settings")[2] and said not in Ui(a, "op").get("/settings")[2]
    print("export: the CAN buses and their MQTT passwords only for admins, counted in the "
          "audit record  OK")


# ---------------------------------------------------------------- the restore preview
def test_preview_names_every_sign_in_setting() -> None:
    count = 0
    for section in ("ldap", "oidc"):
        for f in dataclasses.fields(getattr(AppConfig(), section)):
            old, new = AppConfig(), AppConfig()
            was = getattr(getattr(old, section), f.name)
            setattr(getattr(new, section), f.name,
                    not was if isinstance(was, bool) else "admin" if f.name == "default_role"
                    else "SECRET-or-value")
            lines = settings_routes._setting_changes(old, new)
            assert len(lines) == 1 and lines[0].startswith(section.upper()), (f.name, lines)
            assert f.name not in lines[0] or "_" not in f.name, ("no label", f.name, lines)
            if f.name in ("bind_password", "client_secret"):
                assert "SECRET" not in lines[0] and lines[0].endswith(": changed"), lines
            count += 1
    old, new = AppConfig(), AppConfig()
    new.session_timeout_s = old.session_timeout_s + 600
    new.updates.allow_peer_install = True
    lines = settings_routes._setting_changes(old, new)
    assert len(lines) == 2 and lines[0].startswith("Session lifetime"), lines
    assert settings_routes._setting_changes(AppConfig(), AppConfig()) == []
    print(f"restore preview: each of {count} LDAP / OIDC settings, the session lifetime and "
          "peers' installs is named; secrets only as changed  OK")


# ---------------------------------------------------------------- who may sign in with SSO
def test_oidc_rules() -> None:
    users = [*USERS, *({"username": n, "password_hash": "", "role": r, "source": s}
                       for n, r, s in (("boss", "admin", "oidc"), ("eve", "viewer", "oidc"),
                                       ("dir", "viewer", "ldap")))]
    form = {"oidc_enabled": "on", "oidc_issuer": "https://accounts.google.com",
            "oidc_client_id": "c", "oidc_client_secret": "s3cret-x", "oidc_default_role": "viewer"}
    with App({"users": users}) as a:
        start(a)
        ui = Ui(a, "admin")
        assert ui.post("/settings/oidc", form)[0] == 303
        page = ui.get("/settings")[2]
        assert "Anyone with a Google account may get the default role" in page
        # refused: said why, what was typed is shown again, nothing saved
        for more, why in (({"oidc_allowed_domains": "good.com http://x/"}, "'http://x/' is not a domain"),
                          ({"oidc_allowed_domains": "straße.de"}, "as registered (xn--"),
                          ({"oidc_required_claims": "tid=1\nnonsense"}, "'nonsense' is not"),
                          ({"oidc_allowed_domains": " ".join(f"d{i}.com" for i in range(51))},
                           "At most 50")):
            st, _h, page = ui.post("/settings/oidc", {**form, **more})
            assert st == 400 and why in page and "type them once more" in page, (why, st)
            assert next(iter(more.values())).split()[-1] in page, "typed text lost"
            assert not a.state.config.oidc.allowed_domains, a.state.config.oidc
        st, _h, _p = ui.post("/settings/oidc", {
            **form, "oidc_client_secret": "", "oidc_allowed_domains": "@Example.com, b.org\nb.org",
            "oidc_required_claims": " tid = T 1 \r\n\r\nu=a=b\n"})
        o = a.state.config.oidc
        assert st == 303 and o.allowed_domains == ["example.com", "b.org"], (st, o)
        assert o.required_claims == ["tid=T 1", "u=a=b"] and o.client_secret == "s3cret-x", o
        assert on_disk(a)["oidc"]["allowed_domains"] == ["example.com", "b.org"]
        assert "Anyone with a Google account" not in ui.get("/settings")[2]
        # a page from before the upgrade doesn't have them: kept
        assert ui.post("/settings/oidc", form)[0] == 303
        assert a.state.config.oidc == o, a.state.config.oidc
        # sign out the SSO accounts, but not the one that saves; no other kind
        was = {u.username: u.pwd_version for u in a.state.config.users}
        assert Ui(a, "boss").post("/settings/oidc", {**form, "oidc_sign_out": "on"})[0] == 303
        now = {u.username: (u.pwd_version - was[u.username], u.no_role)
               for u in a.state.config.users}
        assert now == {"admin": (0, False), "op": (0, False), "boss": (0, False),
                       "eve": (1, True), "dir": (0, False)}, now
    print("SSO: allowed domains and required claims checked, kept by an older page; the other "
          "SSO accounts signed out on request  OK")


def test_suspended_admin_does_not_count() -> None:
    """An SSO admin whose last sign-in was refused can't be the one who is left."""
    def sso(**more) -> dict:
        return {"username": "boss", "password_hash": "", "role": "admin", "source": "oidc", **more}
    oidc = {"enabled": True, "issuer": "https://idp.example", "client_id": "c",
            "client_secret": "s", "admin_group": "a"}
    for suspended in (True, False):
        # (who acts: an open-access admin, as nobody can delete the own account)
        with App({"users": [USERS[0], sso(no_role=suspended)], "oidc": oidc,
                  "admin_ui": {"require_login": False, "anonymous_role": "admin"}}) as a:
            start(a)
            for path, text in (("role", "Cannot demote the last admin."),
                               ("delete", "Cannot delete the last admin.")):
                st, _h, page = Ui(a, None).post(f"/settings/users/{path}",
                                                {"username": "admin", "role": "viewer"})
                if suspended:
                    assert st == 400 and text in page, (path, st)
                    assert a.state.config.get_user("admin").role == "admin"
                else:
                    assert st == 303, (path, st)
            # the suspended one itself may go
            if suspended:
                assert Ui(a, None).post("/settings/users/delete", {"username": "boss"})[0] == 303
    # an LDAP user's spellings, deleted together
    with App({"users": [{"username": n, "password_hash": "", "role": "admin", "source": "ldap"}
                        for n in ("Ann", "ann")] + [sso(no_role=True)], "oidc": oidc,
              "ldap": {"enabled": True, "server_uri": "ldaps://x", "user_dn_template": "{username}"},
              "admin_ui": {"require_login": False, "anonymous_role": "admin"}}) as a:
        start(a)
        st, _h, page = Ui(a, None).post("/settings/users/delete", {"username": "ann"})
        assert st == 400 and "Cannot delete the last admin." in page, st
        # LDAP off, a restore, a reload: the suspended one is no admin who is left either
        st, _h, page = Ui(a, None).post("/settings/ldap", {
            "ldap_server_uri": "ldaps://x", "ldap_user_dn_template": "{username}"})
        assert st == 400 and "The other admin accounts were refused" in page, st
        assert a.state.config.ldap.enabled
        off = AppConfig.from_dict(json.loads(json.dumps(a.state.config.to_dict())))
        off.ldap.enabled = False
        assert any("were refused at" in p for p in reload._refusals(a.state.config, off)[0])
        folder = os.path.join(a.state.data_dir, "backups")
        with open(os.path.join(folder, "config-20260101T000000Z.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(off.to_dict(), fh)
        st, _h, page = Ui(a, None).post("/settings/backups/restore",
                                        {"name": "config-20260101T000000Z.json"})
        assert st == 400 and "admin accounts left were refused at" in page, (st, page[:200])
    # the sign-out box offers itself for accounts noted elsewhere, too
    for source, want in (("https://idp.example c", False), ("https://old c", True),
                         ("https://idp.example d", True)):
        with App({"users": [USERS[0], sso(oidc_sub="b", oidc_from=source)], "oidc": oidc}) as a:
            start(a)
            page = Ui(a).get("/settings")[2]
            assert ("data-tick-on-change" in page) is want, source
    print("the last admin: one whose sign-in was refused doesn't count  OK")


def test_every_admin_suspended() -> None:
    """Admins who are all suspended may sign in again: their sign-in method can't be switched
    off, nor the last of them go; what one who can sign in saves stays possible."""
    def sso(name: str, **more) -> dict:
        return {"username": name, "password_hash": "", "role": "admin", "source": "oidc", **more}
    oidc = {"enabled": True, "issuer": "https://idp.example", "client_id": "c",
            "client_secret": "s", "admin_group": "a"}
    form = {"oidc_issuer": "https://idp.example", "oidc_client_id": "c", "oidc_admin_group": "a"}
    on = {**form, "oidc_enabled": "on"}
    anyone = {"require_login": False, "anonymous_role": "admin"}

    def backup(a: App, doc: dict) -> dict:
        name = "config-20260102T000000Z.json"
        folder = os.path.join(a.state.data_dir, "backups")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        return {"name": name}

    with App({"users": [sso("boss"), sso("eve")], "oidc": oidc, "admin_ui": anyone}) as a:
        start(a)
        ui = Ui(a, None)
        assert ui.post("/settings/oidc", {**on, "oidc_sign_out": "on"})[0] == 303
        assert a.state.config.admins_now() == (2, 0)
        st, _h, page = ui.post("/settings/oidc", form)
        assert st == 400 and "every admin account comes from OIDC" in page, st
        assert a.state.config.oidc.enabled
        off = json.loads(json.dumps(a.state.config.to_dict()))
        off["oidc"]["enabled"] = False
        assert any("need their sign-in method on" in p for p in
                   reload._refusals(a.state.config, AppConfig.from_dict(off))[0])
        st, _h, page = ui.post("/settings/backups/restore", backup(a, off))
        assert st == 400 and "need their sign-in method on" in page, st
        # corrections go on
        assert ui.post("/settings/oidc", {**on, "oidc_admin_group": "b"})[0] == 303
    # an LDAP admin while LDAP is off can't be the one who is left either
    with App({"users": [sso("boss", no_role=True), {"username": "ann", "password_hash": "",
                                                    "role": "admin", "source": "ldap"}],
              "oidc": oidc, "admin_ui": anyone}) as a:
        start(a)
        for path in ("role", "delete"):
            st, _h, page = Ui(a, None).post(f"/settings/users/{path}",
                                            {"username": "boss", "role": "viewer"})
            assert st == 400 and "the last admin." in page, (path, st)
    # one who can sign in, beside a suspended one
    with App({"users": [sso("boss"), sso("eve", no_role=True)], "oidc": oidc}) as a:
        start(a)
        ui = Ui(a, "boss")
        for more in ({}, {"oidc_admin_group": "b"}, {"oidc_sign_out": "on"}):
            assert ui.post("/settings/oidc", {**on, **more})[0] == 303, more
        assert ui.post("/settings/oidc", form)[0] == 400
        doc = json.loads(json.dumps(a.state.config.to_dict()))
        assert ui.post("/settings/backups/restore", backup(a, doc))[0] == 303
        doc["users"] = [sso("boss", no_role=True)]
        st, _h, page = Ui(a, "boss").post("/settings/backups/restore",
                                          {**backup(a, doc), "accounts": "on"})
        assert st == 400 and "the only admin accounts left were refused at" in page, st
        assert "need their sign-in method on" not in page
    print("every admin suspended: SSO stays on, the last one stays, corrections are saved  OK")


def test_restore_brings_rules() -> None:
    """A backup with SSO rules while there is no local admin: said before and after."""
    boss = {"username": "boss", "password_hash": "", "role": "admin", "source": "oidc"}
    oidc = {"enabled": True, "issuer": "https://idp.example", "client_id": "c",
            "client_secret": "s", "admin_group": "a"}
    ruled = {"oidc": {**oidc, "allowed_domains": ["example.com"]}}
    said = "It brings back rules for who may sign in with SSO"
    for now, then, before, after in (
            ([boss], [boss], "there is no local admin account", True),
            ([USERS[0], boss], [boss], "its user accounts have no local admin", False),
            ([USERS[0], boss], [USERS[0], boss], "", False)):
        cur = AppConfig.from_dict({"users": now, "oidc": oidc})
        backup = AppConfig.from_dict({"users": then, **ruled})
        notes = settings_routes._restore_preview("x", cur, backup, None)["notes"]
        assert [before in n for n in notes if said in n] == ([True] if before else []), notes
        with App({"users": then, **ruled}) as a:
            start(a)
            a.state.config.users = AppConfig.from_dict({"users": now}).users
            a.state.config.oidc.allowed_domains = []
            a.loop.run_until_complete(a.state.write_config())
            folder = os.path.join(a.state.data_dir, "backups")
            name = next(n for n in sorted(os.listdir(folder)) if n.startswith("config-") and
                        "example.com" in open(os.path.join(folder, n), encoding="utf-8").read())
            ui = Ui(a, "boss")
            assert (said in ui.get(f"/settings?restore={name}")[2]) is bool(before)
            st, h, page = ui.post("/settings/backups/restore", {"name": name})
            assert st == 303, page[:300]
            assert a.state.config.oidc.allowed_domains == ["example.com"]
            page = ui.get(header(h, "location").partition("#")[0])[2]
            assert (said in page) is after, (now, then)
    # the same rules as now: nothing new
    same = AppConfig.from_dict({"users": [boss], **ruled})
    assert not [n for n in settings_routes._restore_preview("x", same, same, None)["notes"]
                if said in n]
    print("a restore that brings SSO rules back without a local admin says so  OK")


# ---------------------------------------------------------------- admin TLS
def test_admin_tls_by_path() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        cert, key = os.path.join(tmp, "m.pem"), os.path.join(tmp, "m.key")
        selfsigned.generate(cert, key, "plc")
        plc = {"id": "m1", "name": "PLC", "enabled": False, "serial": {"port": "/dev/ttyS9"},
               "network": {"port": 4001, "tls": True, "tls_cert": cert, "tls_key": key}}
        fields = {"tls_cert": cert, "tls_key": key, "hsts_max_age": "0"}
        with App({"users": USERS, "mappings": [plc]}) as a:
            start(a)
            st, _h, body = Ui(a).post("/settings/tls", fields)
            assert st == 400 and "are a mapping's: give the admin UI a pair of its own" in body, st
            assert a.state.config.admin_ui.tls_key == ""
        # stored so already (an earlier version took it): the form still saves
        with App({"users": USERS, "mappings": [plc],
                  "admin_ui": {"tls_cert": cert, "tls_key": key}}) as a:
            start(a)
            st, _h, body = Ui(a).post("/settings/tls", {**fields, "hsts_max_age": "600"})
            assert st == 303 and a.state.config.admin_ui.hsts_max_age == 600, st
    print("admin TLS by path: a mapping's certificate and key refused; a stored pair kept  OK")


def test_generate_without_a_folder() -> None:
    with App({"users": USERS}) as a:
        start(a)
        path = os.path.join(a.state.data_dir, "tls")
        with open(path, "w", encoding="utf-8") as fh:   # something else has the name
            fh.write("x")
        st, _h, body = Ui(a).post("/settings/tls/generate", {})
        assert st == 400 and "Could not generate a certificate: " in body, (st, body[:200])
        assert a.state.config.admin_ui.tls_cert == ""
        os.remove(path)
        st, _h, _body = Ui(a).post("/settings/tls/generate", {})
        assert st in (200, 303) and a.state.config.admin_ui.tls_cert, st
        if os.name == "posix":
            assert os.stat(path).st_mode & 0o077 == 0, oct(os.stat(path).st_mode)
    print("generate a certificate: tls/ can't be made: the reason in the form  OK")


# ---------------------------------------------------------------- notifications
def test_nothing_to_test() -> None:
    with App({"users": USERS}) as a:
        start(a)
        ui = Ui(a)
        st, h, _body = ui.post("/settings/notifications", {
            "then": "test", "notify_smtp_host": "smtp.example.com", "notify_smtp_port": "587",
            "notify_smtp_security": "starttls", "notify_email_from": "gw@example.com",
            "notify_webhook_format": "json"})
        assert st == 303, st
        page = ui.get(header(h, "location").partition("#")[0])[2]
        assert "there is nothing to test" in page and "test notification was sent" not in page
        assert a.state.config.notifications.smtp_host == "smtp.example.com", "saved"
    print("notifications: a test with no webhook and no recipient says so  OK")


# ---------------------------------------------------------------- the event loop
def test_pages_rendered_off_the_loop() -> None:
    m = {"id": "m1", "name": "scale", "enabled": False, "serial": {"port": "/dev/ttyS9"},
         "network": {"port": 4001}}
    rendered: list[tuple[str, bool]] = []
    render, get = jinja2.Template.render, jinja2.Environment.get_template
    loop_thread = threading.current_thread()

    def noting(kind, real):
        def call(self, *args, **kw):
            name = str(args[0]) if kind == "load" else str(self.name)
            rendered.append((f"{kind} {name}", threading.current_thread() is loop_thread))
            return real(self, *args, **kw)
        return call

    csv_threads: list = []
    cell = settings_routes._csv_cell

    def noting_cell(value: str) -> str:
        csv_threads.append(threading.current_thread())
        return cell(value)

    with App({"users": USERS, "mappings": [m]}) as a, \
            mock.patch.object(jinja2.Template, "render", noting("render", render)), \
            mock.patch.object(jinja2.Environment, "get_template", noting("load", get)), \
            mock.patch.object(settings_routes, "_csv_cell", noting_cell), \
            mock.patch.object(forms, "_FORM_DEFAULTS", None), \
            mock.patch("ser2netweb.web.server.make_templates",
                       side_effect=AssertionError("a second template environment")):
        start(a)
        ui = Ui(a)
        for path in ("/api/mappings/form", "/api/mappings/m1/form", "/settings"):
            assert ui.get(path)[0] == 200, path
        st, _h, page = ui.post("/api/mappings/save", {"id": "m1", "name": ""})
        assert st == 400 and re.search(r'data-defaults="\{.{50}', page), st
        names = {n for n, _on in rendered}
        assert {"render settings.html", "render _mapping_form.html"} <= names, names
        on_loop = sorted({n for n, on in rendered if on})
        assert not on_loop, f"rendered on the event loop: {on_loop}"
        a.state.audit("127.0.0.1", "test", "a record")
        st, h, body = ui.get("/settings/audit.csv")
        assert st == 200 and body.startswith("time,ip,user,action,detail"), (st, body[:80])
        assert header(h, "content-type") == "text/csv; charset=utf-8"
        assert csv_threads and loop_thread not in csv_threads, "the CSV was made on the loop"
    print("Settings, the mapping form (also a refused one) and the audit CSV are made off the "
          "event loop  OK")


def main() -> None:
    test_saved_while_reloading()
    test_password_changed_meanwhile()
    test_export_can_buses()
    test_preview_names_every_sign_in_setting()
    test_oidc_rules()
    test_suspended_admin_does_not_count()
    test_every_admin_suspended()
    test_restore_brings_rules()
    test_admin_tls_by_path()
    test_generate_without_a_folder()
    test_nothing_to_test()
    test_pages_rendered_off_the_loop()
    print("\nPASS: Settings: what the forms and pages say is what is stored")


if __name__ == "__main__":
    main()
