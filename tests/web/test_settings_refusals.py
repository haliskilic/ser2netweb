"""Settings forms that change nothing: a save that fails, a limit reached, a race lost.

Every Settings form saves through AppState.edit_config(): when config.json can't be
written (a full or read-only disk: ConfigWriteError), the form is shown again as a 400
with the reason in its section, and neither the configuration in use nor config.json
changed. Checked here, in this process (tests/_asgi.App, no server):
  * a failed write for each form that saves something of its own (sign-out, notice, name,
    request log, proxy, session key, API tokens, users, retention, node identity, TLS);
  * the limits and races the forms check under the lock: 50 REST API tokens, 20 access
    tokens per account and 500 in all, a user created / changed while its password was
    hashed, the last admin of an open-access node, two spellings of an LDAP admin;
  * refusals before any save: a personal token's name and days, a user role that is no
    role, an unknown user, a discovery port that is no number, a traffic-history choice,
    a history that can't be deleted now, openssl failing; the flash store's expiry.
(The TLS, import and backup forms: test_settings_backups_tls.py.)

Run: python3 tests/web/test_settings_refusals.py
"""
import html
import os
import re
import sys
import time
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header

from ser2netweb.config import (API_TOKENS_MAX, PERSONAL_TOKENS_MAX, PERSONAL_TOKENS_PER_USER,
                               ConfigWriteError)
from ser2netweb.web import auth
from ser2netweb.web.routes import settings as settings_routes

PW = "refusal-pass-1"
HASH = auth.hash_password(PW)
CSRF = "csrf-refusals-1"
DISK_FULL = "No space left on device (a test's disk)"


def users(*extra: dict) -> list:
    return [{"username": "admin", "password_hash": HASH, "role": "admin"},
            {"username": "op", "password_hash": HASH, "role": "operator"}, *extra]


class Ui:
    """A signed-in browser of one account (its session cookie and CSRF token), or a
    visitor without a session (`username` None: open access)."""

    def __init__(self, a: App, username: str | None = "admin") -> None:
        self.a = a
        self.cookie = f"ser2net_csrf={CSRF}"
        if username is not None:
            u = a.state.config.get_user(username)
            tok = auth.issue_session(a.state.config.secret_key, 3600, username, u.pwd_version)
            self.cookie += f"; ser2net_session={tok}"

    def headers(self) -> dict:
        return {"Cookie": self.cookie, "X-CSRF-Token": CSRF}

    def post(self, path: str, fields: dict | None = None):
        """A form post (a list value: the field repeated, as checkboxes send it)."""
        body = urllib.parse.urlencode({"_csrf": CSRF, **(fields or {})}, doseq=True).encode()
        st, h, text = self.a.call("POST", path, raw_body=body, headers={
            **self.headers(), "Content-Type": "application/x-www-form-urlencoded"})
        return st, h, html.unescape(text)

    def get(self, path: str):
        st, h, body = self.a.call("GET", path, headers=self.headers())
        return st, h, html.unescape(body)


def disk(a: App) -> bytes:
    with open(a.state.store.path, "rb") as fh:
        return fh.read()


def start(a: App) -> None:
    """config.json as a start writes it."""
    a.loop.run_until_complete(a.state.write_config())


def refused(answer, needle: str, status: int = 400, what: str = "") -> str:
    st, _h, body = answer
    assert st == status and needle in body, (what, st, needle, banner(body))
    return body


def banner(body: str) -> str:
    """The text of a page's error banners (for a failure's message)."""
    return " | ".join(m.strip() for m in re.findall(r'class="banner error"[^>]*>(.*?)</div>',
                                                    body, re.S)) or body[:300]


def done(answer, section: str) -> None:
    st, h, body = answer
    assert st == 303 and header(h, "location").endswith(f"/settings#{section}"), (
        st, header(h, "location"), banner(html.unescape(body)))


def flash(ui: Ui) -> str:
    """The message of the Settings page a form's redirect leads to."""
    st, _h, body = ui.get("/settings")
    assert st == 200, st
    return body


async def _no_space(*_a, **_k):
    raise ConfigWriteError(DISK_FULL)


# ---------------------------------------------------------------- a failed write
def test_failed_write_changes_nothing() -> None:
    cfg = {"users": users({"username": "tfa", "password_hash": HASH, "role": "viewer"}),
           "api_token_hash": auth.hash_token("legacy-token-1"),
           "scoped_api_tokens": [{"id": "0123456789abcdef", "name": "collector",
                                  "sha256": "ab" * 32, "scopes": ["history-read"]}]}
    with App(cfg) as a:
        start(a)
        ui = Ui(a)
        c = a.state.config
        before = disk(a)
        forms = [
            ("/settings/sessions/signout-others", {}, lambda: c.get_user("admin").pwd_version),
            ("/settings/login-notice", {"login_notice": "Authorised use only",
                                        "login_notice_url": ""},
             lambda: c.admin_ui.login_notice),
            ("/settings/node-name", {"node_name": "gw-north"}, lambda: c.admin_ui.node_name),
            ("/settings/request-log", {"request_log": "off"}, lambda: c.admin_ui.request_log),
            ("/settings/mcp", {"mcp": "on"}, lambda: c.admin_ui.mcp),
            ("/settings/proxy", {"public_url": "", "trusted_proxies": "10.1.2.3"},
             lambda: list(c.admin_ui.trusted_proxies)),
            ("/settings/sessions/revoke-all", {}, lambda: c.secret_key),
            ("/settings/api-token/revoke", {}, lambda: c.api_token_hash),
            ("/settings/api-tokens/scopes", {"id": "0123456789abcdef",
                                             "scope": ["history-read", "fleet-monitor"]},
             lambda: c.scoped_api_tokens[0].scopes),
            ("/settings/users", {"username": "newbie", "role": "viewer",
                                 "password": "newbie-pass-1", "password2": "newbie-pass-1"},
             lambda: [u.username for u in c.users]),
            ("/settings/users/expiry", {"expire_days": "400"},
             lambda: c.external_users_expire_days),
            ("/settings/retention", {"trace_max_age_days": "9", "log_max_age_days": "30"},
             lambda: (c.trace_max_age_days, c.log_max_age_days)),
            ("/settings/users/signout", {"username": "op"}, lambda: c.get_user("op").pwd_version),
            ("/settings/users/password", {"username": "op", "password": "op-new-pass-2",
                                          "password2": "op-new-pass-2"},
             lambda: c.get_user("op").password_hash),
            ("/settings/cluster/identity", {}, lambda: (c.instance_id, c.secret_key)),
            ("/settings/tls", {"tls_cert": "", "tls_key": "", "hsts_max_age": "600"},
             lambda: c.admin_ui.hsts_max_age),
        ]
        sections = {"/settings/sessions/signout-others": "account",
                    "/settings/users/expiry": "users"}
        with mock.patch.object(a.state, "asave", _no_space):
            for path, fields, value in forms:
                was = value()
                body = refused(ui.post(path, fields), DISK_FULL, what=path)
                assert value() == was, (path, was, value())
                if path in sections:
                    assert f'id="{sections[path]}"' in body, path
        assert disk(a) == before, "config.json was written"
        assert c.external_users_expire_days != 400, "the expiry form's value was not taken"
        # the same forms work once the disk takes the file again
        done(ui.post("/settings/node-name", {"node_name": "gw-north"}), "admin-interface")
        assert c.admin_ui.node_name == "gw-north" and b"gw-north" in disk(a)
    print("a failed write: each Settings form answers 400 with the reason, the configuration "
          "in use and config.json unchanged; the same form saves once it can  OK")


# ---------------------------------------------------------------- limits and races
def test_token_limits() -> None:
    many = [{"id": f"{i:016x}", "name": f"tok-{i}", "sha256": f"{i:064x}", "role": "viewer"}
            for i in range(1, API_TOKENS_MAX + 1)]
    mine = [{"id": f"{i:016x}", "name": f"p-{i}", "sha256": f"{i + 9000:064x}",
             "role": "viewer", "user": "op", "source": "local"}
            for i in range(1, PERSONAL_TOKENS_PER_USER + 1)]
    with App({"users": users(), "api_tokens": many, "personal_tokens": mine}) as a:
        start(a)
        admin, op = Ui(a), Ui(a, "op")
        assert len(a.state.config.api_tokens) == API_TOKENS_MAX
        refused(admin.post("/settings/api-tokens", {"name": "one-more", "role": "viewer"}),
                f"There are {API_TOKENS_MAX} tokens already")
        assert len(a.state.config.api_tokens) == API_TOKENS_MAX
        # personal tokens: the form's own checks first
        refused(op.post("/settings/access-tokens", {"name": "bad name!", "role": "viewer"}),
                "A token name is 1-64 characters")
        refused(op.post("/settings/access-tokens", {"name": "ok", "role": "viewer",
                                                    "expires_days": "soon"}),
                "Enter 0 (never) or a number of days from 1 to")
        refused(op.post("/settings/access-tokens", {"name": "ok", "role": "viewer",
                                                    "expires_days": "99999"}),
                "Enter 0 (never) or a number of days from 1 to")
        refused(op.post("/settings/access-tokens", {"name": "p-21", "role": "viewer"}),
                f"You have {PERSONAL_TOKENS_PER_USER} tokens already")
        # an admin with none of its own, but 500 in all
        tokens = a.state.config.personal_tokens
        while len(tokens) < PERSONAL_TOKENS_MAX:
            t = tokens[-1]
            tokens.append(type(t)(id=f"{len(tokens) + 1:016x}", name=f"x-{len(tokens)}",
                                  sha256=f"{len(tokens) + 20000:064x}", role="viewer",
                                  user=f"gone{len(tokens) // 20}", source="local"))
        refused(admin.post("/settings/access-tokens", {"name": "mine", "role": "admin"}),
                f"There are {PERSONAL_TOKENS_MAX} access tokens already")
        assert not any(t.user == "admin" for t in tokens)
    print(f"limits: {API_TOKENS_MAX} REST API tokens, {PERSONAL_TOKENS_PER_USER} access "
          f"tokens per account, {PERSONAL_TOKENS_MAX} in all; a token's name and days  OK")


def test_password_hashing_races() -> None:
    with App({"users": users()}) as a:
        start(a)
        ui = Ui(a)
        real = a.state.password_work.run

        def meanwhile(change):
            async def run(fn, *args):
                out = await real(fn, *args)
                change()
                return out
            return run

        from ser2netweb.config import User
        # another admin created the same account while this one hashed its password
        with mock.patch.object(a.state.password_work, "run", meanwhile(
                lambda: a.state.config.users.append(User(username="Twin", password_hash=HASH,
                                                         role="viewer")))):
            refused(ui.post("/settings/users", {"username": "twin", "role": "operator",
                                                "password": "twin-pass-12",
                                                "password2": "twin-pass-12"}),
                    "User 'Twin' already exists.")
        assert [u.username.casefold() for u in a.state.config.users].count("twin") == 1
        assert a.state.config.get_user("Twin").role == "viewer", "replaced by the form's"
        # ... or deleted the account whose password is being set
        with mock.patch.object(a.state.password_work, "run", meanwhile(
                lambda: a.state.config.users.remove(a.state.config.get_user("Twin")))):
            refused(ui.post("/settings/users/password", {
                "username": "Twin", "password": "twin-new-pass-1",
                "password2": "twin-new-pass-1"}), "User not found.")
        assert a.state.config.get_user("Twin") is None
        # the problem the form finds before hashing: an unknown user, its own password
        refused(ui.post("/settings/users/password", {"username": "ghost", "password": "x" * 12,
                                                     "password2": "x" * 12}), "User not found.")
        refused(ui.post("/settings/users/password", {"username": "admin", "password": "x" * 12,
                                                     "password2": "x" * 12}),
                "To change your own password, use the form at the top")
    print("races: an account created, or deleted, while a password was hashed: refused, "
          "nothing doubled  OK")


def test_users_panel_refusals() -> None:
    ldap = {"enabled": True, "server_uri": "ldap://dc.example.test", "user_dn_template":
            "{username}@example.test", "admin_group": "cn=admins,dc=example,dc=test"}
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"},
                     {"username": "Bob", "password_hash": "", "role": "admin", "source": "ldap"},
                     {"username": "bob", "password_hash": "", "role": "admin", "source": "ldap"},
                     {"username": "op", "password_hash": HASH, "role": "operator"}],
           "ldap": ldap}
    with App(cfg) as a:
        start(a)
        ui = Ui(a)
        refused(ui.post("/settings/users/role", {"username": "ghost", "role": "viewer"}),
                "User not found.")
        refused(ui.post("/settings/users/role", {"username": "op", "role": "superuser"}),
                "Invalid role.")
        refused(ui.post("/settings/users/totp-reset", {"username": "ghost"}), "User not found.")
        refused(ui.post("/settings/users/totp-reset", {"username": "op"}),
                "'op' doesn’t use two-factor sign-in.")
        refused(ui.post("/settings/users/signout", {"username": "ghost"}), "User not found.")
        was = a.state.config.get_user("admin").password_hash
        refused(ui.post("/settings/password", {"current": PW, "password": "a-new-pass-1",
                                               "password2": "another-pass-1"}),
                "Passwords do not match.")
        assert a.state.config.get_user("admin").password_hash == was
        # signing yourself out everywhere from the Users panel keeps this session
        st, h, _b = ui.post("/settings/users/signout", {"username": "admin"})
        assert st == 303 and any(k == "set-cookie" and v.startswith("ser2net_session=")
                                 for k, v in h), h
        # the LDAP admin whose other spelling would go with it: the local admin stays,
        # so both go (one account in two letter cases)
        ui = Ui(a)
        done(ui.post("/settings/users/delete", {"username": "Bob"}), "users")
        assert [u.username for u in a.state.config.users] == ["admin", "op"]
        assert "Its accounts in another letter case were deleted too: bob." in flash(ui)
    # an open-access node (anonymous admin): its only admin account can't go, nor the
    # LDAP admin whose two spellings are the only admins
    cfg = {"users": [{"username": "Bob", "password_hash": "", "role": "admin", "source": "ldap"},
                     {"username": "bob", "password_hash": "", "role": "admin", "source": "ldap"}],
           "admin_ui": {"require_login": False, "anonymous_role": "admin"}, "ldap": ldap}
    with App(cfg) as a:
        start(a)
        visitor = Ui(a, None)
        refused(visitor.post("/settings/users/delete", {"username": "Bob"}),
                "Cannot delete the last admin.")
        a.state.config.users.pop()   # one admin account left
        refused(visitor.post("/settings/users/delete", {"username": "Bob"}),
                "Cannot delete the last admin.")
        assert [u.username for u in a.state.config.users] == ["Bob"]
    print("Users panel: unknown accounts, a role that is none, two-factor that is off, the "
          "last admin of an open-access node, an LDAP admin's two spellings  OK")


def test_other_form_refusals() -> None:
    with App({"users": users()}) as a:
        start(a)
        ui = Ui(a)
        body = refused(ui.post("/settings/cluster", {"discovery_port": "forty",
                                                     "key": "typed-secret-key"}),
                       "Cluster discovery port must be a number.")
        assert "typed-secret-key" not in body and "type them once more" in body
        refused(ui.post("/settings/history/line", {"key": "m-abc", "mode": "bigger"}),
                "Invalid choice.")
        refused(ui.post("/settings/history/line", {"key": "nonsense", "mode": "off"}),
                "There is no mapping or CAN bus with the traffic history key nonsense.")
        refused(ui.post("/settings/history/delete", {"key": "nonsense"}),
                "There is no mapping or CAN bus with the traffic history key nonsense.")
        with mock.patch.object(a.state.history, "delete",
                               mock.AsyncMock(side_effect=PermissionError(13, "in use"))):
            refused(ui.post("/settings/history/delete", {"key": "m-gone1"}),
                    "The traffic history of m-gone1 can't be deleted now:")
        with mock.patch.object(a.state.history, "delete", mock.AsyncMock(return_value="deleted")):
            done(ui.post("/settings/history/delete", {"key": "m-gone1"}), "traffic-history")
            assert "The traffic history of m-gone1 was deleted." in flash(ui)
        with mock.patch.object(a.state.history, "delete", mock.AsyncMock(return_value="cleared")):
            done(ui.post("/settings/history/delete", {"key": "m-live1"}), "traffic-history")
            assert "The traffic history of m-live1 was cleared; recording goes on." in flash(ui)
        # a default language that is none keeps the one set
        lang = a.state.config.admin_ui.language
        done(ui.post("/settings/access", {"require_login": "on", "anonymous_role": "viewer",
                                          "default_language": "xx"}), "access")
        assert a.state.config.admin_ui.language == lang
        # the audit page: a page number that is no number is the first page, one past
        # the end the last
        def audit(page: str) -> str:
            st, _h, body = ui.get(f"/settings/audit?page={page}")
            assert st == 200, (page, st)
            # (the language switch leads back to this very address)
            return "\n".join(ln for ln in body.splitlines() if "lang-switch" not in ln)

        # (an audit record of the steps above may still be on its way: until it is written
        # the pages can differ for that alone)
        for _ in range(50):
            if audit("two") == audit("1") == audit("999"):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("page 'two' / '999' are not the first / last page")
        # (the audit log is the admins')
        op = Ui(a, "op")
        st, _h, _b = op.get("/settings/audit")
        assert st == 403, st
        # self-signed generation that fails: the reason, nothing configured
        from ser2netweb.web import selfsigned
        with mock.patch.object(selfsigned, "generate",
                               side_effect=selfsigned.CertError("openssl failed: no entropy")):
            refused(ui.post("/settings/tls/generate"),
                    "Could not generate a certificate: openssl failed: no entropy")
        assert a.state.config.admin_ui.tls_cert == ""
    print("refusals before a save: a discovery port, a traffic-history choice or key, a "
          "history that can't be deleted now, a language, an audit page, openssl failing  OK")


def test_flash_store_bounds() -> None:
    flash_store = settings_routes._Flash()
    now = [1000.0]
    with mock.patch.object(settings_routes.time, "monotonic", lambda: now[0]):
        flash_store.put("old-browser", "admin", section="x", ok="old", error=None)
        now[0] += settings_routes.FLASH_TTL_S + 1
        flash_store.put("new-browser", "admin", section="x", ok="new", error=None)
        assert "old-browser" not in flash_store._items, "an expired one is dropped at a put"
        assert flash_store.take("new-browser", "admin")["ok"] == "new"
    print("flash store: an expired message is dropped when the next one is put  OK")


def main() -> None:
    t0 = time.monotonic()
    test_failed_write_changes_nothing()
    test_token_limits()
    test_password_hashing_races()
    test_users_panel_refusals()
    test_other_form_refusals()
    test_flash_store_bounds()
    print(f"\nPASS: Settings forms that change nothing ({time.monotonic() - t0:.1f}s)")


if __name__ == "__main__":
    main()
