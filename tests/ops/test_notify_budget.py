"""Notifications: one slow channel, many events at once, and what the last message says.

  * the webhook and the e-mail of an event go out at the same time: a webhook that times out
    doesn't hold up the e-mail, and each failure is still reported for its channel;
  * client events and failed sign-ins get part of the 20 a minute and of the queue: a device
    lost in the same look is still sent; an event left out for a full queue is logged;
  * a device or link lost, back and lost again within the repeat interval is sent when the
    interval ends, if it is still so, and not when it came back or its mapping is gone;
  * a password sign-in at a Microsoft mail server: said once in the log at the start and in
    Settings, not without a user name, for another server or with notifications off;
  * a certificate file renewed without a reload is said once: the listener serves the old one.

Run: python3 tests/ops/test_notify_budget.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._asgi import App

from ser2netweb import certwatch, notify
from ser2netweb.config import AdminUI, NotificationSettings
from ser2netweb.web import auth
from ser2netweb.web.certinfo import CertInfo


def _notifier(**settings):
    s = NotificationSettings(enabled=True, webhook_url="http://127.0.0.1:9/x",
                             events=["device_lost", "device_back", "client_disconnected",
                                     "login_failed"], **settings)
    lines: list[str] = []
    config = types.SimpleNamespace(notifications=s, admin_ui=AdminUI(), instance_id="i",
                                   mappings=[], users=[], personal_tokens=[])
    state = types.SimpleNamespace(config=config, log=lines.append,
                                  supervisor=types.SimpleNamespace(all_status=lambda: {}))
    return notify.Notifier(state), lines


async def test_channels_together():
    n, _lines = _notifier(email_to="a@x", smtp_host="mail")
    mailed = threading.Event()

    def webhook(*_a, **_k):
        # (as a webhook that times out, but only after the e-mail has gone)
        assert mailed.wait(20), "the e-mail waited for the webhook"
        raise TimeoutError("timed out")

    def mail(*_a, **_k):
        mailed.set()
        return "e-mail warning"
    real = notify.send_webhook, notify.send_email
    notify.send_webhook, notify.send_email = webhook, mail
    try:
        warnings: list[str] = []
        errors = await n.deliver("device_lost", "m", "x", warnings=warnings)
    finally:
        notify.send_webhook, notify.send_email = real
    assert [f.channel for f in errors] == ["webhook"] and "timed out" in str(errors[0]), errors
    assert warnings == ["e-mail warning"], warnings
    print("a webhook that times out does not delay the e-mail  OK")


async def test_reserved_budget():
    n, lines = _notifier(repeat_s=0)
    sent: list[str] = []

    async def deliver(event, *_a, **_k):
        sent.append(event)
        return []
    n.deliver = deliver  # type: ignore[method-assign]
    for i in range(25):
        n.emit("client_disconnected", f"m:{i}", "m", f"10.0.0.{i}:1")
    assert n.emit("device_lost", "b", "PLC", "gone")
    task = asyncio.ensure_future(n._worker())
    await asyncio.wait_for(n._queue.join(), 10)
    task.cancel()
    assert sent.count("client_disconnected") == notify.NOISY_PER_MINUTE, sent
    assert sent[-1] == "device_lost", sent
    assert any("rate limit (15/min for client and sign-in events)" in x for x in lines), lines
    # a queue full of clients still takes a device; what is left out is logged
    n, lines = _notifier(repeat_s=0)
    got = [n.emit("login_failed", str(i), "", "x") for i in range(260)]
    assert sum(got) == notify.NOISY_QUEUE, sum(got)
    assert n.emit("device_lost", "b", "PLC", "gone")
    assert len(lines) == 1 and "not sent: login_failed" in lines[0], lines
    print("client and sign-in events leave room for the others; a full queue is logged  OK")


def test_last_state_is_sent():
    n, _lines = _notifier(repeat_s=300)
    clock = [1000.0]
    real = notify.time
    notify.time = types.SimpleNamespace(monotonic=lambda: clock[0], strftime=real.strftime)

    def queued():
        out = []
        while not n._queue.empty():
            out.append(n._queue.get_nowait()[0])
        return out
    lost, back = {"b": {"state": "reconnecting"}}, {"b": {"state": "running", "device": "/dev/x"}}
    names = {"b": "PLC"}
    try:
        n.emit("device_lost", "b", "PLC", "gone")
        clock[0] += 30
        n.emit("device_back", "b", "PLC", "/dev/x")
        clock[0] += 50
        assert not n.emit("device_lost", "b", "PLC", "gone again")
        n._catch_up(lost, names)
        assert queued() == ["device_lost", "device_back"]
        clock[0] += 250   # (the interval of device_lost is over)
        n._catch_up(lost, names)
        assert queued() == ["device_lost"]
        n._catch_up(lost, names)
        assert queued() == []
        # lost again and back: what was sent last is still right, nothing more
        clock[0] += 10
        n.emit("device_back", "b", "PLC", "/dev/x")
        n.emit("device_lost", "b", "PLC", "gone")   # (held back)
        clock[0] += 400
        n._catch_up(back, names)
        assert "device_lost" not in queued(), "sent although the device is back"
        n.emit("device_back", "b", "PLC", "/dev/x")
        n.emit("device_lost", "b", "PLC", "gone")
        n.emit("device_back", "b", "PLC", "/dev/x")
        n.emit("device_lost", "b", "PLC", "gone")
        queued()
        clock[0] += 400
        n._catch_up({}, {})   # (its mapping is gone)
        assert queued() == [] and not n._held and not n._told
    finally:
        notify.time = real
    print("lost again within the interval: sent once it ends, if still so  OK")


async def test_microsoft_note():
    for want, more in ((1, {}), (0, {"smtp_username": ""}), (0, {"smtp_host": "mail.example"}),
                       (1, {"smtp_host": "SMTP-mail.outlook.com."})):
        settings = {"email_to": "a@x", "smtp_host": "smtp.office365.com", "smtp_username": "u",
                    "smtp_password": "p", **more}
        n, lines = _notifier(**settings)
        await n.start()
        await n.stop()
        said = [x for x in lines if "Microsoft 365" in x]
        assert len(said) == want, (more, lines)
        assert "'p'" not in " ".join(lines)
    n, lines = _notifier(email_to="a@x", smtp_host="smtp.office365.com", smtp_username="u")
    n.settings.enabled = False
    await n.start()
    await n.stop()
    assert not lines, lines
    print("a password at a Microsoft mail server: one line at the start  OK")


def test_microsoft_note_in_settings():
    for host, want in (("smtp.office365.com", True), ("mail.example", False)):
        with App({"users": [{"username": "root", "password_hash": auth.hash_password("x" * 12),
                             "role": "admin"}],
                  "notifications": {"smtp_host": host, "smtp_username": "u"}}) as a:
            cfg = a.state.config
            tok = auth.issue_session(cfg.secret_key, 600, "root", cfg.users[0].pwd_version)
            st, _h, page = a.call("GET", "/settings",
                                  headers={"Cookie": f"{auth.SESSION_COOKIE}={tok}"})
            assert st == 200, st
            assert ("signs in to a Microsoft mail server" in page) is want, host
    print("... and a banner in Settings  OK")


async def test_certificate_not_loaded():
    context = types.SimpleNamespace(ser2netweb_certificate="old")
    lines: list[str] = []
    state = types.SimpleNamespace(log=lines.append, data_dir=os.getcwd(),
                                  admin_guard=types.SimpleNamespace(ssl=context),
                                  config=types.SimpleNamespace(mappings=[]))
    watch = certwatch.CertWatch(state)
    cert = certwatch.Certificate("admin", "", "cert.pem", CertInfo(
        "cn", [], 0.0, 9e9, False, sha256="new"))

    async def current(max_age=0):
        return [cert]
    watch.current = current  # type: ignore[method-assign]
    sent: list[tuple] = []

    def emit(*a, **_k):
        sent.append(a)
        return True
    real = certwatch.load_notices, certwatch.kept_unused
    certwatch.load_notices = lambda _p: {}
    certwatch.kept_unused = lambda *_a: {}
    try:
        await watch.check(emit)
        await watch.check(emit)
        assert len(sent) == 1 and "reload ser2netweb" in sent[0][3], sent
        assert len(lines) == 1, lines
        context.ser2netweb_certificate = "new"   # (reloaded)
        await watch.check(emit)
        assert len(sent) == 1
    finally:
        certwatch.load_notices, certwatch.kept_unused = real
    print("a certificate renewed without a reload: said once  OK")


def main():
    asyncio.run(test_channels_together())
    asyncio.run(test_reserved_budget())
    test_last_state_is_sent()
    asyncio.run(test_microsoft_note())
    test_microsoft_note_in_settings()
    asyncio.run(test_certificate_not_loaded())
    print("\nPASS: notification channels, budget and last state")


if __name__ == "__main__":
    main()
