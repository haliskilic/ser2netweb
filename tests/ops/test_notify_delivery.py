"""How a notification reaches its receiver, or why it did not (ser2netweb/notify.py).

  * a webhook URL that can't be used (a space from a wrapped line, a port that is none):
    the log line and the page say so without quoting it (it may hold a token);
  * "user:password@" in a webhook URL is sent as HTTP Basic authentication, and not to
    where a redirect leads;
  * a recipient the mail server refuses doesn't keep the others from getting the mail, with
    one message to all and with one each; who was left out is reported; when nobody got it,
    that is a failure;
  * an e-mail has Date, Message-ID (one per message) and Auto-Submitted;
  * a host name with letters outside ASCII: the default sender and EHLO are encoded; the
    page blames the sender address, not the password;
  * an event no channel took doesn't start its repeat interval.

Run: python3 tests/ops/test_notify_delivery.py
"""
from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import email.utils
import json
import os
import socketserver
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import notify
from ser2netweb.config import AdminUI, NotificationSettings

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Hook(BaseHTTPRequestHandler):
    """Records (path, Authorization); answers what server.answer says: a status, or the
    address to redirect to."""

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.got.append((self.path, self.headers.get("Authorization")))
        answer = self.server.answer if self.command == "POST" else 200
        self.send_response(302 if isinstance(answer, str) else answer)
        if isinstance(answer, str):
            self.send_header("Location", answer)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET = _answer

    def log_message(self, *a):
        pass


class Smtp(socketserver.StreamRequestHandler):
    """Takes mail (server.mails: (recipients, text)); server.refuse: {address: answer}."""

    def handle(self):
        def say(line):
            self.wfile.write(line.encode() + b"\r\n")
        say("220 test")
        rcpt: list = []
        while line := self.rfile.readline():
            line = line.decode("ascii", "replace").strip()
            cmd = line.upper()
            if cmd.startswith(("EHLO", "HELO")):
                self.server.ehlo.append(line.split()[1])
                say("250 test")
            elif cmd.startswith("MAIL FROM"):
                rcpt = []
                say("250 ok")
            elif cmd.startswith("RCPT TO"):
                who = line.split(":", 1)[1].strip(" <>")
                if who in self.server.refuse:
                    say(self.server.refuse[who])
                else:
                    rcpt.append(who)
                    say("250 ok")
            elif cmd == "DATA":
                say("354 go")
                lines = []
                while (ln := self.rfile.readline()) not in (b".\r\n", b""):
                    lines.append(ln.decode("ascii"))
                self.server.mails.append((rcpt, "".join(lines)))
                say("250 queued")
            elif cmd == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


def _serve(cls, handler, **attrs):
    srv = cls(("127.0.0.1", 0), handler)
    for name, value in attrs.items():
        setattr(srv, name, value)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _close(*servers):
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _notifier(**settings):
    s = NotificationSettings.from_dict(dict({"enabled": True, "events": ["device_lost"]},
                                            **settings))
    lines: list = []
    st = types.SimpleNamespace(config=types.SimpleNamespace(
        notifications=s, mappings=[], admin_ui=AdminUI(), instance_id="i1"), log=lines.append)
    return notify.Notifier(st), s, lines


async def test_unusable_url_is_not_quoted():
    for url, secrets in (
            ("https://127.0.0.1/services/T0/XyZsecre tTOKEN99", ("XyZ", "TOKEN99")),
            ("https://127.0.0.1/bot12:AAsecret\r\n  Token/send", ("AAsecret", "Token/")),
            ("https://bot:hunter2/x@127.0.0.1/hook", ("hunter2",)),
            ("https://[hunter2/x", ("hunter2",))):
        n, s, lines = _notifier(webhook_url=url)
        assert await n._send("device_lost", "PLC", "gone") == (["webhook"], ["webhook"])
        shown = (await n.deliver("device_lost", "PLC", "gone"))[0].shown()
        for text in (*lines, shown):
            assert not any(x in text for x in secrets), text
            assert "the webhook URL has characters that can't be sent" in text, text
    print("a webhook URL that can't be used: said, never quoted  OK")


async def test_user_info():
    hook = _serve(HTTPServer, Hook, got=[], answer=204)
    other = _serve(HTTPServer, Hook, got=[], answer=204)
    port = hook.server_address[1]
    try:
        for info, plain in (("bot:hunter2", "bot:hunter2"), ("tokenOnly", "tokenOnly:"),
                            ("b%40t:p%2Fw%C5%9F", "b@t:p/wş"), ("kullanıcı:şifre", "kullanıcı:şifre")):
            n, s, lines = _notifier(webhook_url=f"http://{info}@127.0.0.1:{port}/h?x=a@b")
            errors = await n.deliver("device_lost", "PLC", "gone")
            assert errors == [], [str(e) for e in errors]
            assert hook.got.pop() == ("/h?x=a@b", "Basic " + base64.b64encode(
                plain.encode()).decode()), info
        # a redirect to another address: followed without the password
        hook.answer = f"http://127.0.0.1:{other.server_address[1]}/there"
        warnings: list = []
        assert await n.deliver("device_lost", "PLC", "gone", warnings=warnings) == []
        assert other.got == [("/there", None)], other.got
        assert len(warnings) == 1 and "redirected" in warnings[0], warnings
        # none in the URL: no header
        hook.answer = 204
        s.webhook_url = f"http://127.0.0.1:{port}/plain"
        assert await n.deliver("device_lost", "PLC", "gone") == []
        assert hook.got[-1] == ("/plain", None), hook.got[-1]
    finally:
        _close(hook, other)
    print("user:password@ in the webhook URL: HTTP Basic, not along a redirect  OK")


def _mail(srv, to, **more):
    return _notifier(email_to=to, smtp_host="127.0.0.1", smtp_port=srv.server_address[1],
                     smtp_security="none", **more)


async def test_refused_recipient():
    srv = _serve(socketserver.ThreadingTCPServer, Smtp, mails=[], ehlo=[],
                 refuse={"gone@example.com": "550 no such user"})
    try:
        for separately in (True, False):
            for answer in ("550 no such user", "451 try later"):
                srv.refuse = {"gone@example.com": answer}
                for to in ("gone@example.com, ops@example.com, lead@example.com",
                           "ops@example.com, gone@example.com, lead@example.com"):
                    srv.mails.clear()
                    n, s, lines = _mail(srv, to, email_separately=separately)
                    tried, failed = await n._send("device_lost", "PLC", "gone")
                    got = sorted(r for rcpt, _t in srv.mails for r in rcpt)
                    assert got == ["lead@example.com", "ops@example.com"], (separately, to, got)
                    assert (tried, failed) == (["e-mail"], []), failed   # (it reached somebody)
                    assert len(lines) == 1 and f"gone@example.com ({answer})" in lines[0], lines
        # everybody refused: a failure
        srv.refuse = {"gone@example.com": "550 no such user", "old@example.com": "550 moved"}
        for separately in (True, False):
            n, s, lines = _mail(srv, "gone@example.com, old@example.com",
                                email_separately=separately)
            assert await n._send("device_lost", "PLC", "gone") == (["e-mail"], ["e-mail"])
            assert "failed" in lines[0] and "gone@" in lines[0] and "old@" in lines[0], lines
    finally:
        _close(srv)
    print("a refused recipient: the others get the mail, and it is reported  OK")


async def test_mail_headers():
    srv = _serve(socketserver.ThreadingTCPServer, Smtp, mails=[], ehlo=[], refuse={})
    try:
        n, s, lines = _mail(srv, "a@example.com, b@example.com",
                            email_from="Ops <ops@plant.example>", email_separately=True)
        assert await n.deliver("device_lost", "PLC", "gone") == []
        mails = [email.message_from_string(t, policy=email.policy.default)
                 for _r, t in srv.mails]
        assert len(mails) == 2
        for m in mails:
            assert m["Date"] and email.utils.parsedate_to_datetime(m["Date"]).tzinfo, m["Date"]
            assert m["Message-ID"].endswith("@plant.example>"), m["Message-ID"]
            assert m["Auto-Submitted"] == "auto-generated"
            assert len(m.get_all("Message-ID")) == len(m.get_all("To")) == 1
        assert mails[0]["Message-ID"] != mails[1]["Message-ID"]
    finally:
        _close(srv)
    print("e-mail: Date, a Message-ID per message, Auto-Submitted  OK")


async def test_host_name_outside_ascii():
    srv = _serve(socketserver.ThreadingTCPServer, Smtp, mails=[], ehlo=[], refuse={})
    real = notify.socket
    names = {"host": "HALİL-PC", "fqdn": "HALİL-PC.fabrika.local"}

    class Socket:
        """The socket module on a machine with that name (smtplib asks it, too)."""
        def __getattr__(self, name):
            return getattr(real, name)

        def gethostname(self):
            return names["host"]

        def getfqdn(self, name=""):
            return names["fqdn"]

    notify.socket = notify.smtplib.socket = Socket()
    try:
        for sender in ("", "ops@plant.example"):
            for name in ("", "Hat 2"):
                n, s, lines = _mail(srv, "a@example.com", email_from=sender)
                n.state.config.admin_ui.node_name = name
                errors = await n.deliver("device_lost", "PLC", "gone")
                assert errors == [], (sender, name, [str(e) for e in errors])
                assert srv.mails[-1][1].isascii() and srv.ehlo[-1].startswith("xn--"), srv.ehlo
        assert notify.ascii_host("ö" * 70) == "localhost"
        assert notify.ascii_host("gw_1.example") == "gw_1.example"
        # a From nobody can send, and no user name or password: not their fault
        n, s, lines = _mail(srv, "a@example.com", email_from="ş@plant.example")
        n.state.config.admin_ui.node_name = "Hat 2"
        shown = (await n.deliver("device_lost", "PLC", "gone"))[0].shown()
        assert "the sender address has characters that can't be sent" in shown, shown
    finally:
        notify.socket = notify.smtplib.socket = real
        _close(srv)
    tr = json.load(open(os.path.join(ROOT, "ser2netweb", "locale", "tr.json"), encoding="utf-8"))
    assert tr["the sender address has characters that can't be sent"]
    print("a host name outside ASCII: mail goes out; an unsendable From is named  OK")


async def test_failed_event_is_no_repeat():
    hook = _serve(HTTPServer, Hook, got=[], answer=503)
    n, s, lines = _notifier(webhook_url=f"http://127.0.0.1:{hook.server_address[1]}/h",
                            repeat_s=300)
    worker = asyncio.create_task(n._worker(n._queue))
    try:
        assert n.emit("device_lost", "m1", "PLC", "gone")
        await asyncio.wait_for(n._queue.join(), 20)
        hook.answer = 204
        assert n.emit("device_lost", "m1", "PLC", "gone"), "held back, though it never arrived"
        await asyncio.wait_for(n._queue.join(), 20)
        assert not n.emit("device_lost", "m1", "PLC", "gone"), "it arrived: a repeat"
        assert len(hook.got) == 2, hook.got
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        _close(hook)
    print("an event no channel took is sent again at its next time  OK")


def main():
    asyncio.run(test_unusable_url_is_not_quoted())
    asyncio.run(test_user_info())
    asyncio.run(test_refused_recipient())
    asyncio.run(test_mail_headers())
    asyncio.run(test_host_name_outside_ascii())
    asyncio.run(test_failed_event_is_no_repeat())
    print("\nPASS: notification delivery")


if __name__ == "__main__":
    main()
