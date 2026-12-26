"""Sign-in's rarer turns, in this process (no socket):

  * Settings -> Two-factor sign-in: a wrong current password counts under the account's
    name, is logged and audited (totp_failed); past the limit the right one waits too;
  * SSO: a provider that doesn't answer holds a few worker threads, not all of them, and
    past the queue the sign-in page says so (429); failed callbacks count per address (an
    IPv6 one by its /64), apart from password sign-ins, and are neither audited nor notified
    past the limit, while an SSO sign-in that works isn't held up; a provider that announced http:// addresses works as
    soon as it is corrected;
  * LDAP groups that could not be read are not lost ones: the sign-in is refused with a
    message of its own, the account keeps its role and its sessions; one whose account has
    no more than the default role signs in with that as before;
  * X-Forwarded-Host / Forwarded on several header lines: every line counts for open access
    and the first-run setup;
  * a port of thousands of digits in Host or Origin is no port (no 500);
  * a two-factor secret of a length base32 can't have is noted at the start and matches no
    code; after too many wrong codes the sign-in form has the user's own name;
  * a password file or a piped password that begins with a byte order mark;
  * a REST request that fails under the public URL's path gets JSON too.

Run: python3 tests/web/test_sign_in_edges.py
"""
from __future__ import annotations

import asyncio
import io
import os
import sys
import tempfile
import threading
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from ser2netweb import accounts
from ser2netweb.config import AppConfig
from ser2netweb.web import auth, ldap_auth, oidc_auth, totp

PW = "edge-pass-12"
CSRF = "edge-csrf"
FORM = {"Cookie": f"ser2net_csrf={CSRF}"}
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
ISSUER = "https://sso.example.com/realms/main"
OIDC = {"enabled": True, "issuer": ISSUER, "client_id": "c", "client_secret": "s"}


# (made with the lowest cost: these tests check many passwords)
PW_HASH = f"scrypt:1024:8:1$00${auth._scrypt(PW, bytes(1), (1024, 8, 1), 32).hex()}"


def account(name: str, role: str = "admin", **more) -> dict:
    return {"username": name, "password_hash": PW_HASH, "role": role,
            "pwd_version": 5, **more}


def session(a: App, name: str) -> dict:
    user = a.state.config.get_user(name)
    token = auth.issue_session(a.state.config.secret_key, 3600, name, user.pwd_version)
    return {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session={token}"}


def audit(a: App, action: str) -> list[str]:
    try:
        with open(a.state.audit_path, encoding="utf-8") as fh:
            return [ln for ln in fh.read().split("\n") if f"\t{action}\t" in ln]
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------- two-factor settings
def test_two_factor_password_limited() -> None:
    for path, secret in (("enable", ""), ("disable", SECRET)):
        extra = {"totp_secret": secret} if secret else {}
        with App({"users": [account("admin", **extra)]}) as a:
            me = session(a, "admin")
            enrol = auth.sign_payload(a.state.config.secret_key,
                                      {"p": "totp-enrol", "u": "admin", "s": SECRET})

            def post(password: str):
                return a.call("POST", f"/settings/totp/{path}", headers=me, fields={
                    "_csrf": CSRF, "enrol": enrol, "password": password, "code": "x"})

            limit = a.state.name_limiter.max_attempts
            for _ in range(limit):
                st, _h, body = post("wrong")
                assert st == 400 and "Current password is incorrect." in body, (path, st)
            st, _h, body = post(PW)
            assert st == 429 and "Too many attempts" in body, (path, st)
            rows = audit(a, "totp_failed")
            assert len(rows) == limit and "wrong current password" in rows[0], (path, rows[:2])
            assert any("not changed: wrong current password (from 127.0.0.1)" in ln
                       for ln in a.lines), a.lines[-3:]
            a.state.name_limiter.reset("admin")
            post("wrong")
            st, _h, body = post(PW)   # the password is right, the code isn't
            assert st == 400 and "That code is not right" in body, (path, st)
            assert not a.state.name_limiter._fails, "the right password resets the count"
    print("two-factor settings: wrong current passwords are limited, logged and audited  OK")


# ---------------------------------------------------------------- SSO
def provider(fetch):
    """The provider's answers: `fetch(url)` for what is read from it."""
    oidc_auth._DISCOVERY_CACHE.clear()
    return mock.patch.object(oidc_auth.build_authorize_url, "__defaults__", (fetch, ""))


def test_sso_threads_bounded() -> None:
    go_on, lock, running, most = threading.Event(), threading.Lock(), [0], [0]

    def fetch(_url):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        go_on.wait(30)
        with lock:
            running[0] -= 1
        raise OSError("timed out")

    async def burst(a: App) -> list[int]:
        asked = [asyncio.ensure_future(a._call("GET", "/auth/oidc/login", None, None,
                                               "10.0.0.9", "127.0.0.1:8080")) for _ in range(40)]
        # the ones past the queue are answered while the provider still says nothing
        await asyncio.wait(asked, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        go_on.set()
        answers = await asyncio.gather(*asked)
        assert all("Too many sign-ins at the same time" in b for s, _h, b in answers if s == 429)
        return [s for s, _h, _b in answers]

    with provider(fetch), App({"users": [account("admin")], "oidc": OIDC}) as a:
        try:
            got = a.loop.run_until_complete(burst(a))
        finally:
            go_on.set()
        assert most[0] <= 4, f"{most[0]} threads waited for the provider at a time"
        assert (got.count(502), got.count(429)) == (20, 20), got
        assert a.call("GET", "/auth/oidc/login")[0] == 502, "tried again once it is quiet"
    print("SSO: a silent provider holds 4 worker threads at most; past the queue 429  OK")


def test_sso_failures_limited() -> None:
    note = {"notifications": {"enabled": True, "webhook_url": "http://127.0.0.1:9/x"}}
    with App({"users": [account("admin")], "oidc": OIDC, **note}) as a:
        told: list[str] = []
        a.state.notifier.emit = lambda event, *x, **k: told.append(event)  # type: ignore
        limit = a.state.rate_limiter.max_attempts
        got = [a.call("GET", "/auth/oidc/callback?" + query, client=f"2001:db8::{i + 1:x}")[0]
               for i, query in enumerate(["code=x&state=y", "error=access_denied"] * limit)]
        assert got == [400, 403] * (limit // 2) + [429] * limit, got
        assert told == ["login_failed"] * limit, len(told)
        assert len(audit(a, "oidc_login_failed")) == limit
        # password sign-ins have a count of their own (any page can send a browser here)
        assert not a.state.rate_limiter.blocked("2001:db8::1"), "password sign-ins wait too"
        st = a.call("POST", "/login", client="2001:db8::1", headers=FORM, fields={
            "_csrf": CSRF, "username": "admin", "password": "wrong"})[0]
        assert st == 401, st
        # another address, and a sign-in that works from the blocked one
        assert a.call("GET", "/auth/oidc/callback?code=x&state=y", client="10.0.0.1")[0] == 400
        cookie = auth.sign_payload(a.state.config.secret_key, {"s": "y", "n": "n", "r": "r"})
        a.state.config.oidc.default_role = "viewer"
        with mock.patch.object(oidc_auth, "complete",
                               lambda *x, **k: {"preferred_username": "ann"}):
            st, h, _b = a.call("GET", "/auth/oidc/callback?code=x&state=y",
                               client="2001:db8::1", headers={"Cookie": f"ser2net_oidc={cookie}"})
        assert st == 303 and "ser2net_session" in cookies(h), st
        # (it also resets the count, as a password sign-in does for its own)
        assert a.call("GET", "/auth/oidc/callback?code=x&state=y", client="2001:db8::2")[0] == 400
    print("SSO: failed callbacks count per address; past the limit no record, no "
          "notification; a sign-in that works goes on  OK")


def test_sso_provider_corrected() -> None:
    scheme, fetched = ["http"], [0]

    def fetch(_url):
        fetched[0] += 1
        return {"issuer": ISSUER, **{name: f"{scheme[0]}://sso.example.com/{name}" for name in (
            "authorization_endpoint", "token_endpoint", "jwks_uri")}}

    with provider(fetch), App({"users": [account("admin")], "oidc": OIDC}) as a:
        assert a.call("GET", "/auth/oidc/login")[0] == 502
        scheme[0] = "https"
        st = a.call("GET", "/auth/oidc/login")[0]
        assert st == 303, f"{st}: the corrected provider is still refused"
        assert a.call("GET", "/auth/oidc/login")[0] == 303 and fetched[0] == 2, fetched
    oidc_auth._DISCOVERY_CACHE.clear()
    print("SSO: a discovery document that can't be used isn't kept, one that can is  OK")


# ---------------------------------------------------------------- LDAP
def test_unread_groups_are_not_lost() -> None:
    ldap = {"enabled": True, "server_uri": "ldap://dc", "user_dn_template": "uid={username}",
            "admin_group": "s2n-admins", "viewer_group": "people"}
    users = [account("local"), {"username": "erin", "role": "admin", "pwd_version": 5,
                                "source": "ldap", "password_hash": ""}]
    # nothing read; a direct group that gives less; only the default role
    for groups, default in (([], ""), (["cn=people,dc=x"], ""), ([], "viewer")):
        found = ldap_auth.DirectoryGroups(groups)
        found.lookup_failed = True
        with App({"users": users, "ldap": {**ldap, "default_role": default}}) as a, \
                mock.patch.object(ldap_auth, "authenticate", lambda *x, **k: found):
            before = session(a, "erin")

            def sign_in(name: str):
                return a.call("POST", "/login", headers=FORM, fields={
                    "_csrf": CSRF, "username": name, "password": "x"})

            st, _h, body = sign_in("erin")
            erin = a.state.config.get_user("erin")
            assert (erin.role, erin.pwd_version) == ("admin", 5), (groups, default, erin)
            assert st == 503 and "did not say which groups" in body, (st, groups, default)
            assert 'value="erin"' in body, "the name typed stays in the form"
            assert a.call("GET", "/", headers=before)[0] == 200, "the open session goes on"
            assert "could not be read" in audit(a, "ldap_login_denied")[0]
            assert not any("no role any more" in ln for ln in a.lines), a.lines
            if default:   # nobody's role gets lower: as before
                assert sign_in("newcomer")[0] == 303
                assert a.state.config.get_user("newcomer").role == "viewer"
            # the groups were read and give no role: that ends the sessions
            if not default:
                found = ldap_auth.DirectoryGroups()
                assert sign_in("erin")[0] == 401
                assert a.call("GET", "/", headers=before)[0] == 303
    print("LDAP: groups that could not be read refuse that sign-in only; the role and the "
          "open sessions stay  OK")


# ---------------------------------------------------------------- headers
def test_every_forwarded_line_counts() -> None:
    lines = ([("X-Forwarded-Host", "localhost"), ("X-Forwarded-Host", "other.example")],
             [("Forwarded", "host=localhost"), ("Forwarded", "for=192.0.2.4;host=other.example")])
    base = [("Host", "127.0.0.1:8080")]
    with App({"users": [account("admin")],
              "admin_ui": {"require_login": False, "anonymous_role": "admin"}}) as a:
        assert a.call("GET", "/settings", headers=base)[0] == 200
        for extra in lines:
            st = a.call("GET", "/settings", headers=base + extra)[0]
            assert st == 303, f"{st}: let in with {extra}"
    with App({}) as a:
        assert 'name="setup_code"' not in a.call("GET", "/setup", headers=base)[2]
        for extra in lines:
            body = a.call("GET", "/setup", headers=base + extra)[2]
            assert 'name="setup_code"' in body, f"no setup code asked for with {extra}"
    assert auth.foreign_host({"host": "localhost", "x-forwarded-host": "a.example"}) == "a.example"
    print("forwarded host names: every header line counts (open access, first-run setup)  OK")


def test_long_port() -> None:
    port = "9" * 4400
    with App({"users": [account("admin")]}) as a:
        assert a.call("GET", "/healthz", host=f"a:{port}")[0] == 200
        st = a.call("POST", "/login", headers={**FORM, "Origin": f"http://a:{port}"},
                    fields={"_csrf": CSRF, "username": "admin", "password": PW})[0]
        assert st == 403, st
    assert auth._host_port("a:08080", "http") == ("a", "8080")
    print("Host / Origin: a port of thousands of digits is no port  OK")


# ---------------------------------------------------------------- the code step
def test_odd_secret_lengths() -> None:
    for n in range(16, 41):
        secret = ("ABCDEFGH" * 5)[:n]
        assert totp.is_secret(secret) == (n % 8 not in (1, 3, 6)), n
        totp.verify(secret, "000000")   # (no error)
    assert totp.is_secret(totp.new_secret())
    with App({"users": [account("jdoe", totp_secret=SECRET[:25])]}) as a:
        assert any("'jdoe': totp_secret is not" in n for n in a.state.config.load_notes), \
            a.state.config.load_notes
        st, h, _b = a.call("POST", "/login", headers=FORM, fields={
            "_csrf": CSRF, "username": "jdoe", "password": PW})
        assert st == 303 and header(h, "location") == "/auth/totp", st
        st = code_step(a, h)[0]
        assert st == 401, f"{st}: an unusable secret matches no code"
    print("two-factor: a secret with a character lost is noted and matches no code  OK")


def code_step(a: App, headers):
    pending = cookies(headers)["ser2net_2fa"][0]
    return a.call("POST", "/auth/totp", fields={"_csrf": CSRF, "code": "000000"},
                  headers={"Cookie": f"ser2net_csrf={CSRF}; ser2net_2fa={pending}"})


def test_name_kept_after_wrong_codes() -> None:
    for limiter in ("totp_limiter", "rate_limiter"):   # by account, by address
        with App({"users": [account("jdoe", totp_secret=SECRET)]}) as a, \
                mock.patch.object(totp, "verify", lambda *x, **k: None):
            h = a.call("POST", "/login", headers=FORM, fields={
                "_csrf": CSRF, "username": "jdoe", "password": PW})[1]
            lim, key = getattr(a.state, limiter), "jdoe" if limiter[0] == "t" else "127.0.0.1"
            for _ in range(lim.max_attempts):
                lim.record_failure(key)
            st, _h, body = code_step(a, h)
            assert st == 429 and 'value="jdoe"' in body and 'value="admin"' not in body, \
                (limiter, st)
    print("two-factor: past the limit the sign-in form has the user's own name  OK")


# ---------------------------------------------------------------- passwords from files
def test_byte_order_mark() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "pw.txt")
        with open(path, "wb") as fh:
            fh.write(b"\xef\xbb\xbf" + PW.encode() + b"\r\n")
        cfg = AppConfig()
        name, note = accounts.provision_from_env(cfg, {"SER2NETWEB_ADMIN_PASSWORD_FILE": path})
        assert name == "admin", note
        assert auth.verify_password(PW, cfg.users[0].password_hash), "the password is refused"
    assert accounts.read_password(io.StringIO("\ufeff" + PW + "\r\n")) == PW
    # Windows decodes a pipe with its ANSI code page; the mark says that it is UTF-8
    for encoding in ("cp1254", "cp932", "utf-8"):
        for typed, raw in ((PW, b"\xef\xbb\xbf" + PW.encode()), (PW, PW.encode()),
                           ("Şifre-ığü-12", b"\xef\xbb\xbf" + "Şifre-ığü-12".encode())):
            stdin = io.TextIOWrapper(io.BufferedReader(io.BytesIO(raw + b"\r\nmore\r\n")),
                                     encoding=encoding)
            got = accounts.read_password(stdin)
            assert got == typed, (encoding, ascii(got))
    stdin = io.TextIOWrapper(io.BufferedReader(io.BytesIO(b"\xef\xbb\xbfpass-\xfe-12\n")),
                             encoding="cp1254")
    try:
        accounts.read_password(stdin)
    except accounts.AccountError as e:
        assert "UTF-8" in str(e), e
    else:
        raise AssertionError("a password that can't be decoded was taken")
    print("password file / piped password: a byte order mark isn't part of it  OK")


# ---------------------------------------------------------------- a failing REST request
def test_rest_error_under_a_path() -> None:
    with App({"users": [account("admin")],
              "admin_ui": {"public_url": "https://gw.example.com/ser2netweb"}}) as a:
        def broken(*_a, **_k):
            raise RuntimeError("test")

        for path in ("/api/v1/status", "/ser2netweb/api/v1/status"):
            with mock.patch.object(auth, "check_api_token", broken):
                try:
                    st, h, body = failed(a, path)
                except RuntimeError:
                    raise AssertionError("no answer") from None
            assert st == 500 and header(h, "content-type") == "application/json", (path, body)
    print("REST: an unexpected error is JSON under the public URL's path too  OK")


def failed(a: App, path: str):
    """The answer of a request whose handler raises: the server gets the exception after it."""
    sent: list[dict] = []

    async def go():
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent.append(msg)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                 "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
                 "query_string": b"", "root_path": "", "headers": [(b"host", b"127.0.0.1:8080")],
                 "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080)}
        try:
            await a.app(scope, receive, send)
        except RuntimeError:
            pass   # (Starlette raises it again for the server's log)

    a.loop.run_until_complete(go())
    head = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return head["status"], [(k.decode(), v.decode()) for k, v in head["headers"]], body


TESTS = (test_two_factor_password_limited, test_sso_threads_bounded, test_sso_failures_limited,
         test_sso_provider_corrected, test_unread_groups_are_not_lost,
         test_every_forwarded_line_counts, test_long_port, test_odd_secret_lengths,
         test_name_kept_after_wrong_codes, test_byte_order_mark, test_rest_error_under_a_path)


def main() -> None:
    for test in TESTS:
        test()
    print("\nPASS: sign-in's rarer turns")


if __name__ == "__main__":
    main()
