"""Notifications (ser2netweb/notify.py): the edges test_notifications.py leaves out.

  * a webhook URL with letters outside ASCII in its user name and password: percent-
    encoded as UTF-8, the host IDNA-encoded, an IPv6 host bracketed;
  * what a failure says on the page: characters that can't be sent, no SMTP AUTH, no
    STARTTLS (in the page's language: English here);
  * a user name outside ASCII on a server without AUTH: refused before anything is sent;
  * smtp_security "starttls": the connection is upgraded before the sign-in and the
    message (a stand-in SMTP class records the order);
  * the Notifier: a status of a mapping it has no name for is skipped; a mapping's data
    back without a mapping logger goes to the main log; a `sent` callback that fails is
    logged and the worker goes on; sends older than a minute leave the rate window; a
    disk whose space can't be read is no event; a traffic history line without a store
    is skipped, one whose chain check fails is logged; stop() cancels a chain check that
    is under way.

Run: python3 tests/ops/test_notify_edges.py
"""
from __future__ import annotations

import asyncio
import os
import smtplib
import ssl
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import notify, storage
from ser2netweb.config import AdminUI, MappingConfig, NotificationSettings


def test_ascii_url_user_info():
    url = "https://kullanıcı:şifre ğ@örnek.com.tr:8443/yol/ç?q=ü&x=1"
    got = notify.ascii_url(url)
    assert got == ("https://kullan%C4%B1c%C4%B1:%C5%9Fifre%20%C4%9F@xn--rnek-4qa.com.tr:8443/"
                   "yol/%C3%A7?q=%C3%BC&x=1"), got
    assert got.isascii()
    # a user name without a password; an IPv6 host
    assert notify.ascii_url("http://jöe@[2001:db8::1]:8080/hook") == \
        "http://j%C3%B6e@[2001:db8::1]:8080/hook"
    # ASCII stays exactly as it was typed (also what looks encoded already)
    plain = "https://user:p%40ss@hooks.example/x?y=%20"
    assert notify.ascii_url(plain) is plain
    # a host name IDNA can't take: UnicodeError (shown as "can't be sent")
    try:
        notify.ascii_url("https://" + "ö" * 70 + ".example/")
        raise AssertionError("a 70-letter label was encoded")
    except UnicodeError:
        pass
    print("webhook URL outside ASCII: user info percent-encoded, host IDNA, IPv6 kept  OK")


def test_failure_texts():
    hook = notify.Failure("webhook", "generic", UnicodeError("label too long"),
                          "https://ö.example/")
    assert hook.shown() == "Webhook (generic) failed: the webhook URL has characters that " \
                           "can't be sent", hook.shown()
    mail = notify.Failure("e-mail", "mx:587", UnicodeEncodeError("ascii", "ş", 0, 1, "x"), "ş")
    assert mail.shown() == "E-mail via mx:587 failed: the user name or password has " \
                           "characters that can't be sent", mail.shown()
    no_auth = notify.Failure("e-mail", "mx:25", smtplib.SMTPNotSupportedError(
        "SMTP AUTH extension not supported by server."))
    assert no_auth.shown() == "E-mail via mx:25 failed: the server offers no sign-in (SMTP " \
                              "AUTH): leave the user name empty", no_auth.shown()
    no_tls = notify.Failure("e-mail", "mx:25", smtplib.SMTPNotSupportedError(
        "STARTTLS extension not supported by server."))
    assert no_tls.shown() == "E-mail via mx:25 failed: the server does not offer STARTTLS: " \
                             "choose another security setting", no_tls.shown()
    assert str(no_tls) == "e-mail via mx:25 failed: STARTTLS extension not supported by " \
                          "server.", str(no_tls)
    print("failure texts: unsendable characters, no AUTH, no STARTTLS  OK")


class _NoAuthServer:
    def __init__(self):
        self.calls = []

    def ehlo_or_helo_if_needed(self):
        self.calls.append("ehlo")

    def has_extn(self, name):
        self.calls.append(f"has_extn {name}")
        return False

    def docmd(self, *a):
        raise AssertionError(f"sent {a} to a server without AUTH")


def test_login_without_auth_extension():
    srv = _NoAuthServer()
    try:
        notify.login(srv, "kullanıcı", "şifre")
        raise AssertionError("signed in where the server offers no AUTH")
    except smtplib.SMTPNotSupportedError as e:
        assert str(e) == "SMTP AUTH extension not supported by server.", e
    assert srv.calls == ["ehlo", "has_extn auth"], srv.calls
    print("non-ASCII sign-in on a server without AUTH: refused before anything is sent  OK")


class _RecordingSMTP:
    instances: list = []

    def __init__(self, host, port, timeout=None, local_hostname=None):
        self.host, self.port, self.timeout, self.calls = host, port, timeout, []
        _RecordingSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")

    def starttls(self, context=None):
        self.calls.append(("starttls", context))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg, to_addrs=None):
        self.calls.append(("send", msg["To"], to_addrs))


def test_starttls_before_sign_in():
    s = NotificationSettings.from_dict({
        "enabled": True, "events": ["test"], "email_to": "ops@example.com, b@example.com",
        "smtp_host": "mx.example", "smtp_port": 587, "smtp_security": "starttls",
        "smtp_username": "relay", "smtp_password": "pw"})
    real = smtplib.SMTP
    smtplib.SMTP = _RecordingSMTP
    _RecordingSMTP.instances.clear()
    try:
        notify.send_email(s, "test", "", "hello")
        s.email_separately = True
        notify.send_email(s, "test", "", "hello")
    finally:
        smtplib.SMTP = real
    one, each = _RecordingSMTP.instances
    assert (one.host, one.port, one.timeout) == ("mx.example", 587, notify.TIMEOUT_S)
    kinds = [c[0] if isinstance(c, tuple) else c for c in one.calls]
    assert kinds == ["starttls", "login", "send", "quit"], one.calls
    ctx = one.calls[0][1]
    assert isinstance(ctx, ssl.SSLContext) and ctx.check_hostname \
        and ctx.verify_mode == ssl.CERT_REQUIRED, "STARTTLS must check the certificate"
    assert one.calls[1] == ("login", "relay", "pw")
    assert one.calls[2] == ("send", "ops@example.com, b@example.com", None), one.calls[2]
    assert [c for c in each.calls if c[0] == "send"] == [
        ("send", "ops@example.com", ["ops@example.com"]),
        ("send", "b@example.com", ["b@example.com"])], each.calls
    print("STARTTLS: upgraded (certificate checked) before the sign-in and the message; one "
          "message per recipient when asked  OK")


def _notifier(**settings):
    s = NotificationSettings.from_dict(dict({
        "enabled": True, "events": ["device_lost", "data_back", "disk_low", "history_broken"],
        "webhook_url": "http://127.0.0.1:9/hook", "repeat_s": 0}, **settings))
    m = MappingConfig.from_dict({"name": "Line 1", "serial": {"port": "/dev/ttyS9"},
                                 "network": {"port": 4001}})
    lines: list[str] = []
    st = types.SimpleNamespace(config=types.SimpleNamespace(
        notifications=s, mappings=[m], admin_ui=AdminUI(), instance_id="i1"),
        log=lines.append, data_dir=os.getcwd())
    return notify.Notifier(st), st, m, lines


def test_unknown_mapping_and_main_log():
    n, st, m, lines = _notifier()
    # a status of a mapping that has no name (gone from the config meanwhile): skipped
    prev = notify.snapshot({"gone": {"state": "running", "clients": []}})
    now = {"gone": {"state": "reconnecting", "clients": []}}
    assert notify.status_events(prev, now, {}) == []
    # data back after a no-data alarm, and the state has no mapping logger: the main log
    m.options.no_data_alarm_s = 30
    n.silent = {m.id: None}
    n.check_silence({m.id: {"state": "running", "device": "/dev/ttyS9", "last_rx": 1.8e9}})
    assert lines == ["[Line 1] data from /dev/ttyS9 again"], lines
    assert n._queue.qsize() == 1 and n._queue.get_nowait()[:3] == ("data_back", "Line 1",
                                                                    "/dev/ttyS9")
    assert n.silent == {}
    print("status of a mapping without a name skipped; data back to the main log  OK")


async def test_worker_survives_a_failing_callback():
    n, st, m, lines = _notifier()
    delivered = []

    async def deliver(event, mapping, detail, warnings=None, **more):
        delivered.append(event)
        return []

    n.deliver = deliver
    worker = asyncio.create_task(n._worker(n._queue))
    try:
        async def broken(tried, failed):
            raise RuntimeError("audit store closed")

        seen = []

        async def fine(tried, failed):
            seen.append((tried, failed))

        old = time.monotonic() - 120
        n._sent.extend([old, old + 30])  # sends of more than a minute ago
        assert n.emit("device_lost", "k1", "Line 1", "one", sent=broken)
        assert n.emit("device_lost", "k2", "Line 1", "two", sent=fine)
        await asyncio.wait_for(n._queue.join(), 5)
        assert delivered == ["device_lost", "device_lost"], delivered
        assert lines == ["notifications: after device_lost: audit store closed"], lines
        assert seen == [(["webhook"], [])], seen
        assert len(n._sent) == 2 and min(n._sent) > old + 30, n._sent  # the old ones left
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    print("worker: a failing sent() callback is logged, the next event still sent; sends "
          "older than a minute leave the rate window  OK")


async def test_disk_and_history_checks():
    n, st, m, lines = _notifier()
    real_space = storage.space
    storage.space = lambda path: None  # the disk's space can't be read
    try:
        await n.check_disk()
    finally:
        storage.space = real_space
    assert lines == [] and n.disk_low is False and n._queue.empty()

    verified = []

    class Store:
        def usage(self):
            return {"paused": "", "totals": {}}

    class History:
        def present(self):
            return {"s:gone": ("serial", "Line gone", None), "s:1": ("serial", "Line 1", None)}

        def store(self, key):
            return None if key == "s:gone" else store

        async def verify(self, key):
            verified.append(key)
            raise OSError(5, "Input/output error")

    store = Store()
    st.history = History()
    now = time.monotonic()
    # a gap (its queue was full, say) is logged whether or not history_gap is chosen
    store.usage = lambda: {"paused": "", "totals": {"gaps": 1, "bytes": 39000}}
    n.check_history(now)  # (the first look only schedules the chain checks)
    assert lines == ["WARNING: the traffic history of Line 1 (s:1) has a gap: 39000 bytes not "
                     "recorded"], lines
    assert n._queue.empty(), "history_gap is not chosen"
    n.check_history(now + 1)
    assert len(lines) == 1, lines   # (the same gap is said once)
    lines.clear()
    assert n._history_verifying is None
    assert set(n._history_verify_at) == {"s:1"}, n._history_verify_at  # none for no store
    n.check_history(now + notify.HISTORY_FIRST_VERIFY_S + 3600)
    task = n._history_verifying
    assert task is not None
    await asyncio.wait_for(task, 5)
    assert verified == ["s:1"]
    assert lines == ["history s:1: the hash chain could not be checked: "
                     "OSError(5, 'Input/output error')"], lines
    assert n._queue.empty(), "a check that could not run is no broken chain"

    # stop() while a check is under way: cancelled, nothing left running
    hold = asyncio.Event()

    async def slow(key):
        await hold.wait()
        return {"status": "ok"}

    st.history.verify = slow
    n.check_history(now + 3 * notify.HISTORY_FIRST_VERIFY_S + 10 * notify.HISTORY_VERIFY_S)
    task = n._history_verifying
    assert task is not None and not task.done()
    await asyncio.sleep(0)
    await n.stop()
    assert task.cancelled() and n._history_verifying is None
    print("disk space unreadable: no event; history without a store skipped, a failing "
          "chain check logged; stop() cancels a check under way  OK")


def main():
    test_ascii_url_user_info()
    test_failure_texts()
    test_login_without_auth_extension()
    test_starttls_before_sign_in()
    test_unknown_mapping_and_main_log()
    asyncio.run(test_worker_survives_a_failing_callback())
    asyncio.run(test_disk_and_history_checks())
    print("\nPASS: notification edges")


if __name__ == "__main__":
    main()
