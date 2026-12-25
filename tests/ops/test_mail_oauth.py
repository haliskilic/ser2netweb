"""Alert mail through Microsoft 365 without a password (ser2netweb/mail_oauth.py, notify.py),
against stand-ins for Microsoft's token endpoint (HTTPS) and mail server (STARTTLS); nothing
is sent to Microsoft.

  * the token request: the documented form fields, the tenant in the path; the sign-in: AUTH
    XOAUTH2 after STARTTLS with the mailbox and the token; then the message, to all
    recipients or one each;
  * one token serves several mails and is renewed before it ends; a kept one the server
    refuses is replaced once; a refused new one is not kept, nor tried again;
  * another tenant, client id or secret doesn't use the token of the one before;
  * what Microsoft refuses is said in words (secret expired or wrong, unknown app or tenant,
    SMTP sign-in off), and neither the secret nor a token is ever in a message or a log line;
  * a redirect is not followed, an oversized or odd answer is no token, a certificate that
    isn't trusted stops both steps;
  * settings: checks, an unknown method, no password warning, the SMTP settings kept, the
    secret masked (page, change history), a page from before the upgrade.

Run: python3 tests/ops/test_mail_oauth.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import socketserver
import ssl
import sys
import tempfile
import threading
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests._optional import need

from ser2netweb import changes, i18n, mail_oauth, notify
from ser2netweb.config import AdminUI, AppConfig, ConfigError, NotificationSettings
from ser2netweb.web import auth

TENANT = "contoso.onmicrosoft.com"
CLIENT = "00001111-aaaa-2222-bbbb-3333cccc4444"
SECRET = "A1b~C2d.secret/+&="
M365 = {"enabled": True, "events": ["device_lost"], "email_to": "ops@example.com, b@example.com",
        "email_from": "Gateway <alerts@contoso.com>", "email_method": "microsoft365",
        "m365_tenant": TENANT, "m365_client_id": CLIENT, "m365_client_secret": SECRET}


class TokenServer(BaseHTTPRequestHandler):
    """server.answers: what to answer next, (status, body or None for a new token); then new
    tokens. server.asked: (path, form)."""

    def do_POST(self):
        srv = self.server
        form = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("ascii")
        srv.asked.append((self.path, dict(urllib.parse.parse_qsl(form, strict_parsing=True))))
        status, body = srv.answers.pop(0) if srv.answers else (200, None)
        if body is None:
            srv.made += 1
            body = {"token_type": "Bearer", "expires_in": srv.valid,
                    "access_token": f"tok-{srv.made}-" + "x" * 2000}
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        if status in (301, 302, 307):
            self.send_header("Location", f"https://127.0.0.1:{srv.server_address[1]}/elsewhere")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.asked.append(("GET " + self.path, {}))
        self.send_error(404)

    def log_message(self, *a):
        pass


class MailServer(socketserver.StreamRequestHandler):
    """server.refuse: {token prefix: answer}; server.seen: (tls, user, token) per sign-in;
    server.mails: (recipients, text)."""

    def handle(self):
        try:
            self._handle()
        except (OSError, ssl.SSLError):
            pass   # (the client went: an untrusted certificate)

    def _handle(self):
        srv, sock = self.server, self.request
        read, write, tls = self.rfile, self.wfile, False

        def say(line):
            write.write(line.encode() + b"\r\n")
            write.flush()
        say("220 stand-in")
        user, rcpt = "", []
        while line := read.readline():
            line = line.decode("ascii", "replace").strip()
            cmd = line.upper()
            if cmd.startswith("EHLO"):
                say("250-stand-in")
                say(f"250 AUTH {srv.auth}" if tls else "250 STARTTLS")
            elif cmd == "STARTTLS":
                say("220 go")
                sock = srv.tls.wrap_socket(sock, server_side=True)
                read, write, tls = sock.makefile("rb"), sock.makefile("wb"), True
            elif cmd == "AUTH XOAUTH2":
                say("334 ")
                blob = base64.b64decode(read.readline().strip()).decode()
                m = re.fullmatch("user=([^\x01]*)\x01auth=Bearer ([^\x01]*)\x01\x01", blob)
                assert m, blob
                srv.seen.append((tls, m.group(1), m.group(2)[:5]))
                refusal = next((a for t, a in srv.refuse.items()
                                if m.group(2).startswith(t)), None)
                if refusal and refusal.startswith("334"):
                    say(refusal)
                    assert read.readline() == b"\r\n"
                    refusal = "535 5.7.3 Authentication unsuccessful"
                user = "" if refusal else m.group(1)
                say(refusal or "235 2.7.0 Authentication successful")
            elif cmd.startswith("MAIL FROM"):
                rcpt = []
                say("250 ok" if user else "530 5.7.57 Client not authenticated")
            elif cmd.startswith("RCPT TO"):
                rcpt.append(line.split(":", 1)[1].strip(" <>"))
                say("250 ok")
            elif cmd == "DATA":
                say("354 go")
                lines = []
                while (ln := read.readline()) not in (b".\r\n", b""):
                    lines.append(ln.decode("ascii"))
                srv.mails.append((rcpt, "".join(lines)))
                say("250 queued")
            elif cmd == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


class _Mail(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True


class StandIns:
    """Both servers with a certificate of `ca`, in place of Microsoft's addresses."""

    def __init__(self, ca, folder: str):
        cert, key = ca.issue(folder, "ms", ["127.0.0.1"])
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        self.tokens = ThreadingHTTPServer(("127.0.0.1", 0), TokenServer)
        self.tokens.daemon_threads = True
        self.tokens.handle_error = lambda *a: None   # (a handshake the client broke off)
        self.tokens.socket = ctx.wrap_socket(self.tokens.socket, server_side=True)
        self.mail = _Mail(("127.0.0.1", 0), MailServer)
        self.mail.tls = ctx
        self.reset()
        for srv in (self.tokens, self.mail):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.patches = [
            mock.patch.object(mail_oauth, "TOKEN_URL", "https://127.0.0.1:"
                              f"{self.tokens.server_address[1]}/{{tenant}}/oauth2/v2.0/token"),
            mock.patch.object(mail_oauth, "SMTP_HOST", "127.0.0.1"),
            mock.patch.object(mail_oauth, "SMTP_PORT", self.mail.server_address[1])]

    def reset(self) -> None:
        self.tokens.asked, self.tokens.answers = [], []
        self.tokens.valid, self.tokens.made = 3599, 0
        self.mail.seen, self.mail.mails, self.mail.refuse = [], [], {}
        self.mail.auth = "LOGIN XOAUTH2"
        mail_oauth._kept = mail_oauth._failed = None

    def __enter__(self) -> "StandIns":
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc) -> None:
        for p in self.patches:
            p.stop()
        for srv in (self.tokens, self.mail):
            srv.shutdown()
            srv.server_close()


def notifier(**more):
    s = NotificationSettings.from_dict({**M365, **more})
    s.validate()
    lines: list[str] = []
    st = types.SimpleNamespace(config=types.SimpleNamespace(
        notifications=s, mappings=[], admin_ui=AdminUI(), instance_id="i1"), log=lines.append)
    return notify.Notifier(st), s, lines


async def failing(n, lines) -> str:
    """A failed delivery's text for the page; neither it nor the log holds a secret."""
    errors = await n.deliver("device_lost", "PLC", "gone")
    assert len(errors) == 1, errors
    shown, logged = errors[0].shown(), str(errors[0])
    for text in (shown, logged, *lines):
        assert SECRET not in text and "tok-" not in text, text
    assert shown.startswith("E-mail via Microsoft 365 failed: "), shown
    return shown


async def test_delivery(ms: StandIns) -> None:
    n, s, lines = notifier()
    warnings: list[str] = []
    assert await n.deliver("device_lost", "PLC", "gone", warnings=warnings) == [] == warnings
    assert ms.tokens.asked == [(f"/{TENANT}/oauth2/v2.0/token", {
        "client_id": CLIENT, "client_secret": SECRET, "grant_type": "client_credentials",
        "scope": "https://outlook.office365.com/.default"})], ms.tokens.asked
    assert ms.mail.seen == [(True, "alerts@contoso.com", "tok-1")], ms.mail.seen
    (rcpt, text), = ms.mail.mails
    assert rcpt == ["ops@example.com", "b@example.com"]
    assert "From: Gateway <alerts@contoso.com>" in text and "PLC" in text, text
    # the token is kept for the next mail; one message each when asked
    s.email_separately = True
    assert await n.deliver("device_lost", "PLC", "gone") == []
    assert [r for r, _t in ms.mail.mails[1:]] == [["ops@example.com"], ["b@example.com"]]
    assert len(ms.tokens.asked) == 1 and len(ms.mail.seen) == 2
    # two at once: still one request
    ms.reset()
    results = await asyncio.gather(*(n.deliver("device_lost", "PLC", "gone") for _ in range(4)))
    assert results == [[]] * 4 and len(ms.tokens.asked) == 1, ms.tokens.asked
    print("token by client credentials, AUTH XOAUTH2 over STARTTLS, one token for more mails  OK")


async def test_token_life(ms: StandIns) -> None:
    ms.reset()
    n, s, lines = notifier()
    now = [1000.0]
    with mock.patch.object(mail_oauth, "time",
                           types.SimpleNamespace(monotonic=lambda: now[0])):
        for at, asked in ((0, 1), (3290, 1), (3300, 2)):   # (3599 s, renewed 300 s earlier)
            now[0] = 1000.0 + at
            assert await n.deliver("device_lost", "PLC", "gone") == []
            assert len(ms.tokens.asked) == asked, (at, len(ms.tokens.asked))
        for valid in (60, "soon", None, float("nan"), -5):   # short or unreadable: used once
            ms.reset()
            ms.tokens.valid = valid
            for _ in range(2):
                assert await n.deliver("device_lost", "PLC", "gone") == []
            assert len(ms.tokens.asked) == 2, valid
    # a kept token the server doesn't take any more: a new one, once
    ms.reset()
    assert await n.deliver("device_lost", "PLC", "gone") == []
    ms.mail.refuse = {"tok-1": "535 5.7.3 Authentication unsuccessful"}
    assert await n.deliver("device_lost", "PLC", "gone") == []
    assert [t for _tls, _u, t in ms.mail.seen] == ["tok-1", "tok-1", "tok-2"], ms.mail.seen
    assert len(ms.mail.mails) == 2
    # all refused: a new one isn't tried twice, nor kept (the permission may come meanwhile)
    ms.reset()
    ms.mail.refuse = {"tok": "535 5.7.3 Authentication unsuccessful"}
    shown = await failing(n, lines)
    assert "SMTP.SendAsApp" in shown and "535" in shown, shown
    assert len(ms.tokens.asked) == 1 == len(ms.mail.seen)
    ms.mail.refuse = {}
    assert await n.deliver("device_lost", "PLC", "gone") == [] and len(ms.tokens.asked) == 2
    # another secret, app or tenant: a token of its own
    for change in ({"m365_client_secret": "other"}, {"m365_tenant": "fabrikam.com"},
                   {"m365_client_id": CLIENT.replace("1", "2")}):
        other, _s, _l = notifier(**change)
        before = len(ms.tokens.asked)
        assert await other.deliver("device_lost", "PLC", "gone") == []
        assert len(ms.tokens.asked) == before + 1, change
    print("a token is renewed before it ends, replaced when refused, and one app's own  OK")


async def test_refusals(ms: StandIns) -> None:
    n, _s, lines = notifier()

    def aad(code: int, text: str, error: str = "invalid_client") -> dict:
        return {"error": error, "error_codes": [code],
                "error_description": f"AADSTS{code}: {text}\r\nTrace ID: 0000aaaa\r\nTimestamp: x"}
    for status, body, want in (
            (401, aad(7000222, "The provided client secret keys are expired."), "has expired"),
            (401, aad(7000215, f"Invalid client secret {SECRET} provided."), "secret is wrong"),
            (400, aad(700016, "Application not found.", "unauthorized_client"), "no app with this"),
            (400, aad(90002, "Tenant not found.", "invalid_request"), "no organization with"),
            (401, aad(7000112, "Application is disabled."), "app is disabled"),
            (400, aad(70011, f"The scope is wrong ({SECRET}).", "invalid_scope"),
             "no access token: HTTP 400 invalid_scope: AADSTS70011: The scope is wrong (…)."),
            (429, b"<html>slow down</html>", "answered with HTTP 429"),
            (503, b"", "answered with HTTP 503"),
            (400, [1], "answered with HTTP 400"),
            (400, {"error_codes": "x", "error": 5}, "HTTP 400 5"),
            (302, b"", "answered with HTTP 302"),
            (307, b"", "answered with HTTP 307"),
            (200, b"not json", "has no access token"),
            (200, {"access_token": "a\r\nb"}, "has no access token"),
            (200, {"access_token": ["x"]}, "has no access token"),
            (200, b'{"access_token": "' + b"x" * 70000 + b'"}', "has no access token")):
        ms.reset()
        ms.tokens.answers = [(status, body)]
        shown = await failing(n, lines)
        assert want in shown and "Trace ID" not in shown, (status, shown)
        assert len(ms.tokens.asked) == 1 and not ms.mail.seen, ms.tokens.asked
    # the secret as the request carried it (percent-encoded) is masked too
    for echo in (urllib.parse.quote_plus(SECRET), urllib.parse.quote(SECRET, safe="").lower()):
        ms.reset()
        ms.tokens.answers = [(400, {"error": "x", "error_description": f"bad {echo} here"})]
        assert "bad … here" in await failing(n, lines), echo
    odd, _s, odd_lines = notifier(m365_client_secret="a\udc80b")
    ms.reset()
    assert "client secret has characters" in await failing(odd, odd_lines) and not ms.tokens.asked
    # the mail server: SMTP sign-in switched off; the reason as a challenge; no XOAUTH2
    ms.reset()
    ms.mail.refuse = {"tok": "535 5.7.139 Authentication unsuccessful, SmtpClientAuthentication "
                             "is disabled for the Tenant."}
    assert "is switched off for the mailbox or the organization" in await failing(n, lines)
    ms.reset()
    ms.mail.refuse = {"tok": "334 eyJzdGF0dXMiOiI0MDEifQ=="}
    assert "SMTP.SendAsApp" in await failing(n, lines)
    ms.reset()
    ms.mail.auth = "LOGIN PLAIN"
    assert "XOAUTH2 not supported" in await failing(n, lines) and not ms.mail.seen
    # Turkish on the page, English in the log
    ms.reset()
    ms.tokens.answers = [(401, aad(7000222, "expired"))]
    e, = await n.deliver("device_lost", "PLC", "gone")
    tok = i18n.set_language("tr")
    try:
        assert "süresi dolmuş" in e.shown(), e.shown()
    finally:
        i18n.reset(tok)
    assert str(e) == "e-mail via Microsoft 365 failed: HTTP 401 invalid_client: AADSTS7000222: " \
                     "expired", str(e)
    print("refusals in words, without the secret or a token; no redirect followed  OK")


async def test_failure_shared(ms: StandIns) -> None:
    """Mails that wait while a request for a token fails get its answer, as do those of the next
    seconds; then, or for another secret, it is asked for again."""
    ms.reset()
    ms.tokens.answers = [(503, b"")] * 9
    n, _s, lines = notifier()
    results = await asyncio.gather(*(n.deliver("device_lost", "PLC", "gone") for _ in range(4)))
    assert [len(r) for r in results] == [1] * 4 and len(ms.tokens.asked) == 1, ms.tokens.asked
    now = [mail_oauth.time.monotonic()]
    with mock.patch.object(mail_oauth, "time",
                           types.SimpleNamespace(monotonic=lambda: now[0])):
        assert "503" in await failing(n, lines) and len(ms.tokens.asked) == 1
        other, _s, other_lines = notifier(m365_client_secret="other")
        await failing(other, other_lines)
        assert len(ms.tokens.asked) == 2
        ms.tokens.answers = []
        now[0] += mail_oauth.FAILED_S + 1
        assert await n.deliver("device_lost", "PLC", "gone") == [] and len(ms.tokens.asked) == 3
    print("a failed token request answers the mails that wait for it  OK")


async def test_untrusted(ms: StandIns, trusted: str) -> None:
    n, _s, lines = notifier()
    ms.reset()
    with mock.patch.dict(os.environ):
        del os.environ["SSL_CERT_FILE"]
        await failing(n, lines)
        assert not ms.tokens.asked, "the secret went to a server that isn't trusted"
        with mock.patch.object(mail_oauth, "access_token", lambda *a: ("tok-9", False)):
            await failing(n, lines)
        assert not ms.mail.seen, "the token went to a server that isn't trusted"
    print("an untrusted certificate: neither the secret nor a token is sent  OK")


def test_settings_rules() -> None:
    def refused(**more) -> str:
        try:
            NotificationSettings.from_dict({**M365, **more}).validate()
        except ConfigError as e:
            return str(e)
        raise AssertionError(f"taken: {more}")
    for name in ("m365_tenant", "m365_client_id", "m365_client_secret"):
        assert "needs the tenant ID" in refused(**{name: " "}), name
    for tenant in ("common", "Organizations", "a/b", "a?b", "a b", "../x", "x" * 300, "ş.com"):
        assert "The Microsoft 365 tenant" in refused(m365_tenant=tenant), tenant
    for cid in ("my-app", CLIENT + "0", CLIENT.replace("-", "")):
        assert "client ID must be" in refused(m365_client_id=cid), cid
    for sender in ("", "alerts", "a@b\x01c", "@x"):
        assert "needs a sender" in refused(email_from=sender), sender
    for tenant in (TENANT, CLIENT):
        NotificationSettings.from_dict({**M365, "m365_tenant": tenant}).validate()
    # no recipients: nothing of it is needed; the SMTP fields don't matter with it
    NotificationSettings.from_dict({**M365, "email_to": "", "m365_tenant": "",
                                    "webhook_url": "https://x/"}).validate()
    s = NotificationSettings.from_dict({**M365, "smtp_host": "smtp.office365.com",
                                        "smtp_username": "u", "smtp_port": 0})
    s.validate()
    assert not s.microsoft_password
    # another method (hand-edited, a later version's): as before the setting
    notes: list = []
    s = NotificationSettings.from_dict({"email_method": "carrier-pigeon"}, notes, "notifications.")
    assert s.email_method == "smtp" and "carrier-pigeon" in notes[0].text(), notes
    assert NotificationSettings.from_dict({}).email_method == "smtp"
    # the secret in the change history
    base = {"notifications": M365}
    old = changes.full(AppConfig.from_dict(json.loads(json.dumps(base))))
    base["notifications"] = {**M365, "m365_client_secret": "another-secret"}
    diff = json.dumps(changes.diff(old, changes.full(AppConfig.from_dict(base)),
                                   "admin").to_json())
    assert "m365_client_secret" in diff and SECRET not in diff and "another-secret" not in diff
    print("settings: checks, an unknown method, the secret masked in the change history  OK")


def test_settings_page() -> None:
    csrf = "csrf-mail-oauth"
    stored = {"enabled": True, "email_to": "ops@example.com", "smtp_host": "mail.example",
              "smtp_port": 2525, "smtp_security": "ssl", "smtp_username": "u",
              "smtp_password": "pw-1"}
    with App({"users": [{"username": "root", "password_hash": auth.hash_password("x" * 12),
                         "role": "admin"}], "notifications": stored}) as a:
        cfg = a.state.config
        a.loop.run_until_complete(a.state.write_config())
        logged: list[str] = []
        real_log = a.state.log
        a.state.log = lambda m, *args, **kw: (logged.append(str(m)), real_log(m, *args, **kw))
        cookie = (f"ser2net_csrf={csrf}; {auth.SESSION_COOKIE}="
                  + auth.issue_session(cfg.secret_key, 600, "root", cfg.users[0].pwd_version))

        def call(method: str, path: str, fields: dict | None = None):
            body, headers = None, {"Cookie": cookie, "X-CSRF-Token": csrf}
            if fields is not None:
                body = urllib.parse.urlencode({"_csrf": csrf, **fields}).encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            return a.loop.run_until_complete(a._call(method, path, None, headers, "127.0.0.1",
                                                     "127.0.0.1:8080", None, body))
        common = {"notify_enabled": "on", "notify_email_to": "ops@example.com",
                  "notify_email_from": "alerts@contoso.com", "notify_webhook_format": "json",
                  "notify_repeat_min": "5"}
        m365 = {"notify_email_method": "microsoft365", "notify_m365_tenant": TENANT,
                "notify_m365_client_id": f" {CLIENT} ", "notify_m365_client_secret": SECRET}
        # refused: nothing saved, what was typed comes back but the secret
        st, _h, page = call("POST", "/settings/notifications",
                            {**common, **m365, "notify_m365_tenant": "a/b"})
        assert st == 400 and 'value="a/b"' in page and "A1b~C2d" not in page, st
        assert "type them once more" in page
        assert a.state.config.notifications.email_method == "smtp"
        # saved as the page posts it (the other method's fields are disabled there)
        st, h, _page = call("POST", "/settings/notifications", {**common, **m365})
        assert st == 303, (st, _page[:300])
        s = a.state.config.notifications
        assert (s.email_method, s.m365_tenant, s.m365_client_id, s.m365_client_secret) == (
            "microsoft365", TENANT, CLIENT, SECRET)
        assert (s.smtp_host, s.smtp_port, s.smtp_security, s.smtp_username, s.smtp_password) == (
            "mail.example", 2525, "ssl", "u", "pw-1"), "the SMTP settings are kept"
        st, _h, page = call("GET", header(h, "location").partition("#")[0])
        assert st == 200 and TENANT in page and CLIENT in page and "A1b~C2d" not in page
        # blank secret: as stored; a page opened before the upgrade: the method too
        for form in ({**common, **m365, "notify_m365_client_secret": ""},
                     {**common, "notify_smtp_host": "mail.example", "notify_smtp_port": "2525",
                      "notify_smtp_security": "ssl", "notify_smtp_username": "u"}):
            assert call("POST", "/settings/notifications", form)[0] == 303
            assert a.state.config.notifications == s, a.state.config.notifications
        # back to the mail server: the app's settings are kept
        assert call("POST", "/settings/notifications", {
            **common, "notify_email_method": "smtp", "notify_smtp_host": "mail2.example",
            "notify_smtp_port": "587", "notify_smtp_security": "starttls"})[0] == 303
        s = a.state.config.notifications
        assert (s.email_method, s.smtp_host, s.smtp_username, s.m365_client_secret) == (
            "smtp", "mail2.example", "", SECRET), s
        log = "\n".join(logged)
        assert "through Microsoft 365" in log and SECRET not in log
    print("Settings: saved, the secret never shown, the other method's settings kept  OK")


def main() -> None:
    test_settings_rules()
    test_settings_page()
    if need("cryptography", what="the stand-ins for Microsoft's servers (a test CA)"):
        from tests._pki import TestCA
        with tempfile.TemporaryDirectory() as tmp:
            ca = TestCA(tmp)
            with mock.patch.dict(os.environ, {"SSL_CERT_FILE": ca.path, "NO_PROXY": "*"}), \
                    StandIns(ca, tmp) as ms:
                asyncio.run(test_delivery(ms))
                asyncio.run(test_token_life(ms))
                asyncio.run(test_refusals(ms))
                asyncio.run(test_failure_shared(ms))
                asyncio.run(test_untrusted(ms, ca.path))
    print("\nPASS: mail through Microsoft 365 with an app registration")


if __name__ == "__main__":
    main()
