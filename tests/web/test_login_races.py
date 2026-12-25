"""Sign-in, sign-out, first-run setup and two-factor sign-in when something else happens at
the same time or a save fails (tests/_asgi.App, in this process; the directory and the
identity provider are stand-ins):

  * LDAP: a local account that gets the name while the directory's answer waits for the
    lock wins (the sign-in is refused, nothing converted); a directory user whose groups
    give no role is signed out everywhere even when that can't be saved;
  * OIDC: an identity provider whose address isn't https://, or that can't be reached:
    502 with the reason;
  * a password hash of an older version is made again at a sign-in (also one that goes on
    to the two-factor code), but not while the password work is busy, and never over a
    password changed meanwhile;
  * a sign-out whose session can't be remembered ends every session of the account, also
    when that can't be saved;
  * first-run setup: no CSRF token, too many attempts through another host name, a save
    that fails (still no account);
  * two-factor sign-in: a code step whose account changed, too many attempts from the
    address, an LDAP account's settings page, turning it on or off when it is so already,
    an account replaced meanwhile, too many wrong codes, a save that fails.

Run: python3 tests/web/test_login_races.py
"""
import asyncio
import hashlib
import html
import json
import os
import secrets
import sys
import time
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from ser2netweb.config import ConfigWriteError, User
from ser2netweb.web import auth, ldap_auth, oidc_auth, totp

PW = "login-races-1"


def scrypt_hash(password: str, n: int = 2 ** 10, r: int = 8, p: int = 1) -> str:
    """A password hash with a cost of its own (the hash names it: auth._cost); a small one
    by default, as these tests are not about the hashing work (a sign-in renews it)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32,
                        maxmem=64 * 1024 * 1024)
    return f"scrypt:{n}:{r}:{p}${salt.hex()}${dk.hex()}"


HASH = scrypt_hash(PW)
CSRF = "csrf-login-races"
DISK_FULL = "No space left on device (a test's disk)"
LDAP = {"enabled": True, "server_uri": "ldap://dc.example.test",
        "user_dn_template": "uid={username},dc=example,dc=test",
        "operator_group": "cn=ops,dc=example,dc=test"}


def legacy_hash(password: str) -> str:
    """A hash as versions before 2.9 made it ("scrypt$salt$hash", N=2^14, r=8, p=1)."""
    return "scrypt$" + scrypt_hash(password, 2 ** 14).split("$", 1)[1]


async def _no_space(*_a, **_k):
    raise ConfigWriteError(DISK_FULL)


class Visitor:
    """A browser: its cookies (the CSRF one from the start), posts with the token."""

    def __init__(self, a: App, host: str = "127.0.0.1:8080") -> None:
        self.a, self.host = a, host
        self.jar = {"ser2net_csrf": CSRF}

    def sign_in_as(self, username: str) -> "Visitor":
        u = self.a.state.config.get_user(username)
        self.jar["ser2net_session"] = auth.issue_session(self.a.state.config.secret_key, 3600,
                                                         username, u.pwd_version)
        return self

    def headers(self) -> dict:
        return {"Cookie": "; ".join(f"{k}={v}" for k, v in self.jar.items()),
                "X-CSRF-Token": CSRF}

    def _keep(self, h) -> None:
        for name, (value, _attrs) in cookies(h).items():
            if value:
                self.jar[name] = value
            else:
                self.jar.pop(name, None)

    def body(self, fields: dict) -> bytes:
        return urllib.parse.urlencode({"_csrf": CSRF, **fields}).encode()

    def request(self, method: str, path: str, fields: dict | None = None):
        raw = None if fields is None else self.body(fields)
        hdrs = self.headers()
        if raw is not None:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        st, h, text = self.a.call(method, path, raw_body=raw, headers=hdrs, host=self.host)
        self._keep(h)
        return st, h, html.unescape(text)

    def post(self, path: str, fields: dict | None = None):
        return self.request("POST", path, fields or {})

    def get(self, path: str):
        return self.request("GET", path)


def start(a: App) -> None:
    a.loop.run_until_complete(a.state.write_config())


# ---------------------------------------------------------------- LDAP
def test_ldap_races() -> None:
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"},
                     {"username": "erin", "password_hash": "", "role": "viewer",
                      "source": "ldap"}], "ldap": LDAP}
    with App(cfg) as a:
        start(a)
        asked = []

        def directory(groups):
            def authenticate(settings, username, password, log, **kw):
                asked.append(username)
                return ldap_auth.DirectoryGroups(groups) if hasattr(
                    ldap_auth, "DirectoryGroups") else list(groups)
            return authenticate

        # a local account "dave" is made while the directory's answer waits for the lock
        async def race():
            v = Visitor(a)
            await a.state.config_lock.acquire()
            try:
                task = asyncio.ensure_future(a._call(
                    "POST", "/login", {"_csrf": CSRF, "username": "dave", "password": "dir-pw"},
                    v.headers(), "127.0.0.1", "127.0.0.1:8080"))
                # the directory answered and the sign-in waits for the lock (to save the
                # account) - past its check of the name
                lock, end = a.state.config_lock, time.monotonic() + 20
                while not (asked and getattr(lock, "_waiters", None)) \
                        and time.monotonic() < end:
                    await asyncio.sleep(0.01)
                assert asked and lock._waiters, "the sign-in never waited for the lock"
                a.state.config.users.append(User(username="dave", password_hash=HASH,
                                                 role="viewer"))
            finally:
                a.state.config_lock.release()
            return await task

        with mock.patch.object(ldap_auth, "authenticate",
                               directory(["cn=ops,dc=example,dc=test"])):
            st, h, body = a.loop.run_until_complete(race())
        body = html.unescape(body)
        assert asked == ["dave"] and st == 403, (asked, st, body[:300])
        assert "ser2net_session" not in cookies(h)
        dave = [u for u in a.state.config.users if u.username.lower() == "dave"]
        assert len(dave) == 1 and dave[0].source == "local" and dave[0].role == "viewer", dave
        # erin's groups give no role any more: signed out everywhere, kept in memory even
        # when config.json can't be written
        was = a.state.config.get_user("erin").pwd_version
        with mock.patch.object(ldap_auth, "authenticate", directory(["cn=nobody"])), \
                mock.patch.object(a.state, "asave", _no_space):
            st, _h, _b = Visitor(a).post("/login", {"username": "erin", "password": "dir-pw"})
        assert st == 401, st
        assert a.state.config.get_user("erin").pwd_version == was + 1
        assert any("could not save the sign-out of 'erin'" in ln and DISK_FULL in ln
                   for ln in a.lines), a.lines[-5:]
    print("LDAP: a local account made while the answer waited wins (refused, not "
          "converted); a user without a role is signed out also when that can't be saved  OK")


# ---------------------------------------------------------------- OIDC
def test_oidc_login_init_failures() -> None:
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"}],
           "oidc": {"enabled": True, "issuer": "https://idp.example.test", "client_id": "s2n",
                    "client_secret": "oidc-secret"}}
    with App(cfg) as a:
        v = Visitor(a)
        with mock.patch.object(oidc_auth, "build_authorize_url", side_effect=oidc_auth.
                               InsecureEndpoint("authorization_endpoint http://idp/auth")):
            st, _h, body = v.get("/auth/oidc/login")
        assert st == 502 and "the identity provider gives an address that isn’t https://" \
            in body, (st, body[:300])
        with mock.patch.object(oidc_auth, "build_authorize_url",
                               side_effect=OSError(101, "Network is unreachable")):
            st, _h, body = v.get("/auth/oidc/login")
        assert st == 502 and "SSO provider is unreachable." in body, (st, body[:300])
        assert sum("OIDC login init failed" in ln for ln in a.lines) == 2, a.lines
    print("OIDC: an identity provider without https://, or out of reach: 502 with the "
          "reason, logged  OK")


# ---------------------------------------------------------------- hash renewal
def test_hash_renewal_at_sign_in() -> None:
    old = legacy_hash(PW)
    secret = totp.new_secret()
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"},
                     {"username": "tfa", "password_hash": old, "role": "viewer",
                      "totp_secret": secret},
                     {"username": "busy", "password_hash": old, "role": "viewer"},
                     {"username": "moved", "password_hash": old, "role": "viewer"}]}
    with App(cfg) as a:
        start(a)
        users = a.state.config
        # the password is right, the code step comes next: the hash is renewed already
        st, h, _b = Visitor(a).post("/login", {"username": "tfa", "password": PW})
        assert st == 303 and header(h, "location") == "/auth/totp", (st, header(h, "location"))
        tfa = users.get_user("tfa")
        assert not auth.needs_rehash(tfa.password_hash) and auth.verify_password(
            PW, tfa.password_hash) and tfa.pwd_version == 0
        # the password work is busy once the password was checked: not renewed this time
        busy = iter([False, True])
        with mock.patch.object(a.state.password_work, "busy", lambda: next(busy, True)):
            st, h, _b = Visitor(a).post("/login", {"username": "busy", "password": PW})
        assert st == 303 and header(h, "location") == "/", st
        assert users.get_user("busy").password_hash == old
        # an admin set another password while the new hash was made: that one stays
        real = a.state.password_work.run

        async def run(fn, *args):
            out = await real(fn, *args)
            if fn is auth.hash_password:
                users.get_user("moved").password_hash = HASH
            return out

        with mock.patch.object(a.state.password_work, "run", run):
            st, _h, _b = Visitor(a).post("/login", {"username": "moved", "password": PW})
        assert st == 303 and users.get_user("moved").password_hash == HASH
        assert any("password hash of 'tfa' was renewed" in ln for ln in a.lines)
        assert not any("password hash of 'busy'" in ln or "password hash of 'moved'" in ln
                       for ln in a.lines)
    print("sign-in: an older version's hash is made again (before the code step too), not "
          "while the work is busy, never over a password changed meanwhile  OK")


def test_password_set_during_the_check() -> None:
    """Another password set while a check of the old one ran: no session, no token and no
    change with the old one."""
    secret = totp.new_secret()
    names = ("one", "old", "tfa", "code")
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"},
                     *({"username": n, "role": "admin", "pwd_version": 5,
                        "password_hash": legacy_hash(PW) if n == "old" else scrypt_hash(
                            PW, auth._COST[0], auth._COST[1], auth._COST[2])}
                       for n in names)]}
    with App(cfg) as a:
        start(a)
        users = a.state.config
        users.get_user("code").totp_secret = secret
        real = a.state.password_work.run

        def during(name):
            async def run(fn, *args):
                out = await real(fn, *args)
                if fn is auth.verify_password:   # (--set-password, Settings -> Users)
                    u = users.get_user(name)
                    u.password_hash, u.totp_secret = HASH, ""
                    u.pwd_version += 1
                return out
            return mock.patch.object(a.state.password_work, "run", run)
        for name in ("one", "old", "code"):
            v = Visitor(a)
            with during(name):
                st, _h, _b = v.post("/login", {"username": name, "password": PW})
            assert st == 401 and "ser2net_session" not in v.jar, (name, st)
            assert users.get_user(name).password_hash == HASH, "the new password stays"
        # two-factor sign-in turned on with the old password
        tfa = Visitor(a).sign_in_as("tfa")
        enrol = auth.sign_payload(users.secret_key, {"p": "totp-enrol", "u": "tfa",
                                                     "s": secret}, ttl_seconds=60)
        with during("tfa"):
            st, _h, _b = tfa.post("/settings/totp/enable", {
                "password": PW, "enrol": enrol, "code": totp.code_at(secret, time.time())})
        assert st == 409 and not users.get_user("tfa").totp_on, st
        # a token for another node's Fleet updates page
        users.get_user("one").password_hash = scrypt_hash(PW)
        with during("one"):
            st, _h, body = a.call("POST", "/api/v1/fleet/enroll", headers={
                "Content-Type": "application/json"}, raw_body=json.dumps({
                    "user": "one", "password": PW, "scope": "fleet-monitor",
                    "label": "x"}).encode())
        assert st == 401 and not users.scoped_api_tokens, (st, body)
    print("a password set while the old one was checked: no session, two-factor change or "
          "token with the old one  OK")


# ---------------------------------------------------------------- sign-out
def test_sign_out_that_cannot_be_remembered() -> None:
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"}]}
    with App(cfg) as a:
        start(a)
        first = Visitor(a).sign_in_as("admin")
        second = Visitor(a).sign_in_as("admin")
        with mock.patch.object(auth.RevokedSessions, "PER_USER", 1):
            st, _h, _b = first.post("/logout")
            assert st == 303
            was = a.state.config.get_user("admin").pwd_version
            with mock.patch.object(a.state, "asave", _no_space):
                st, h, _b = second.post("/logout")
        assert st == 303 and header(h, "location") == "/login"
        assert a.state.config.get_user("admin").pwd_version == was + 1, "not ended everywhere"
        assert any("could not save the sign-out of 'admin'" in ln for ln in a.lines)
        third = Visitor(a)
        third.jar["ser2net_session"] = second.jar.get("ser2net_session") or "x.y"
        st, _h, _b = Visitor(a).sign_in_as("admin").get("/settings")
        assert st == 200, "a session made after it works"
    print("sign-out: a session that can't be remembered ends all of the account's, also "
          "when that can't be saved  OK")


# ---------------------------------------------------------------- first-run setup
def test_setup_refusals() -> None:
    with App({}) as a:
        v = Visitor(a)
        st, _h, _b = a.call("POST", "/setup", fields={"username": "admin", "password": "x" * 12,
                                                       "password2": "x" * 12})
        assert st == 403, st   # no CSRF token
        # through another host name: the setup code; too many wrong ones from an address
        far = Visitor(a, host="gateway.example.test")
        for _ in range(a.state.rate_limiter.max_attempts):
            st, _h, body = far.post("/setup", {"username": "admin", "password": "x" * 12,
                                              "password2": "x" * 12, "setup_code": "wrong"})
            assert st == 403 and "That setup code is not right." in body, st
        st, _h, body = far.post("/setup", {"username": "admin", "password": "x" * 12,
                                          "password2": "x" * 12, "setup_code": "wrong"})
        assert st == 429 and "Too many attempts." in body, (st, body[:300])
        # a save that fails: still no account, the form again with the name
        with mock.patch.object(a.state, "asave", _no_space):
            st, _h, body = v.post("/setup", {"username": "root-admin", "password": "y" * 12,
                                             "password2": "y" * 12})
        assert st == 400 and DISK_FULL in body and 'value="root-admin"' in body, st
        assert a.state.config.users == [] and not a.state.config.password_set
        st, h, _b = v.post("/setup", {"username": "root-admin", "password": "y" * 12,
                                      "password2": "y" * 12})
        assert st == 303 and a.state.config.get_user("root-admin").role == "admin"
    print("first-run setup: no CSRF token, too many wrong setup codes from an address, a "
          "save that fails (still no account), then made  OK")


# ---------------------------------------------------------------- two-factor sign-in
def test_two_factor_turns() -> None:
    secret = totp.new_secret()
    cfg = {"users": [{"username": "admin", "password_hash": HASH, "role": "admin"},
                     {"username": "tfa", "password_hash": HASH, "role": "viewer",
                      "totp_secret": secret},
                     {"username": "plain", "password_hash": HASH, "role": "viewer"},
                     {"username": "dir", "password_hash": "", "role": "viewer",
                      "source": "ldap"}], "ldap": LDAP}
    with App(cfg) as a:
        start(a)
        users = a.state.config
        def code_step(username: str) -> Visitor:
            """A browser whose password step was right (totp.challenge's cookie)."""
            v = Visitor(a)
            v.jar["ser2net_2fa"] = auth.sign_payload(users.secret_key, {
                "p": "totp", "u": username, "v": users.get_user(username).pwd_version},
                ttl_seconds=300)
            return v

        # the code step of an account whose password changed meanwhile: start again
        v = code_step("tfa")
        users.get_user("tfa").pwd_version += 1
        st, _h, body = v.post("/auth/totp", {"code": totp.code_at(secret, time.time())})
        assert st == 401 and "The sign-in took too long or was ended." in body, st
        assert "ser2net_2fa" not in v.jar, "the pending cookie is deleted"
        # too many wrong attempts from this address: the code step refuses too
        v = code_step("tfa")
        for _ in range(a.state.rate_limiter.max_attempts):
            a.state.rate_limiter.record_failure("127.0.0.1")
        st, _h, body = v.post("/auth/totp", {"code": totp.code_at(secret, time.time())})
        assert st == 429 and "Too many attempts." in body, st
        a.state.rate_limiter.reset("127.0.0.1")
        # an LDAP account's page: set up in the directory
        st, _h, body = Visitor(a).sign_in_as("dir").get("/settings/totp")
        assert st == 200 and "Your account signs in with LDAP: a second factor for it is " \
            "set up there" in body, st
        # on already / off already: the page says so
        tfa = Visitor(a).sign_in_as("tfa")
        st, h, _b = tfa.post("/settings/totp/enable", {"password": PW, "code": "000000"})
        assert st == 303 and header(h, "location") == "/settings/totp", st
        plain = Visitor(a).sign_in_as("plain")
        st, h, _b = plain.post("/settings/totp/disable", {"password": PW, "code": "000000"})
        assert st == 303 and header(h, "location") == "/settings/totp", st

        # turning it on: the enrolment of the page, then the save fails / the account
        # is replaced meanwhile
        def enrol(who: Visitor, username: str) -> tuple[str, str]:
            new = totp.new_secret()
            token = auth.sign_payload(users.secret_key, {"p": "totp-enrol", "u": username,
                                                         "s": new}, ttl_seconds=600)
            return new, token

        new, token = enrol(plain, "plain")
        with mock.patch.object(a.state, "asave", _no_space):
            st, _h, body = plain.post("/settings/totp/enable", {
                "password": PW, "code": totp.code_at(new, time.time()), "enrol": token})
        assert st == 400 and DISK_FULL in body and not users.get_user("plain").totp_on, st
        real = a.state.password_work.run

        async def replaced(fn, *args):
            out = await real(fn, *args)
            i = next(i for i, u in enumerate(users.users) if u.username == "plain")
            users.users[i] = User(username="plain", password_hash=HASH, role="viewer")
            return out

        with mock.patch.object(a.state.password_work, "run", replaced):
            st, _h, body = plain.post("/settings/totp/enable", {
                "password": PW, "code": totp.code_at(new, time.time()), "enrol": token})
        assert st == 409 and "Your account changed meanwhile." in body, st
        assert not users.get_user("plain").totp_on
        # turning it off: a save that fails, then too many wrong codes
        tfa = Visitor(a).sign_in_as("tfa")
        with mock.patch.object(a.state, "asave", _no_space):
            st, _h, body = tfa.post("/settings/totp/disable", {
                "password": PW, "code": totp.code_at(secret, time.time())})
        assert st == 400 and DISK_FULL in body and users.get_user("tfa").totp_on, st
        for _ in range(a.state.totp_limiter.max_attempts):
            st, _h, body = tfa.post("/settings/totp/disable", {"password": PW,
                                                               "code": "not-a-code"})
            assert st == 400, st
        st, _h, body = tfa.post("/settings/totp/disable", {
            "password": PW, "code": totp.code_at(secret, time.time())})
        assert st == 429 and "Too many wrong codes." in body, st
        assert users.get_user("tfa").totp_on
    print("two-factor sign-in: a changed account's code step, an address with too many "
          "attempts, an LDAP account, on / off already, a failed save, an account replaced "
          "meanwhile, too many wrong codes  OK")


def main() -> None:
    t0 = time.monotonic()
    test_ldap_races()
    test_oidc_login_init_failures()
    test_hash_renewal_at_sign_in()
    test_password_set_during_the_check()
    test_sign_out_that_cannot_be_remembered()
    test_setup_refusals()
    test_two_factor_turns()
    print(f"\nPASS: sign-in, setup and two-factor races ({time.monotonic() - t0:.1f}s)")


if __name__ == "__main__":
    main()
