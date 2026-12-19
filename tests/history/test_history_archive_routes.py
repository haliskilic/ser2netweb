"""The archive destinations' page, forms and calls (ser2netweb/web/routes/archive.py) on the
paths tests/history/test_history_archive_web.py does not take: unknown or deleted
destinations, refused bodies, Test connection and its limit, a destination switched off,
the host key and passphrase forms, and what the page says after a form (its flash). In this
process (tests/_asgi.py).

Checked:
  * the page's calls (an admin's session): Test connection of a saved destination, audited,
    at most TESTS_PER_MINUTE a minute (429); Upload now of one switched off (409); a host key
    body that is none, or for a destination that is no SFTP one (400); a passphrase that is
    no text (400); a preview of an unknown format (as text); a destination deleted while it
    was changed or deleted (404), a change refused at the write (400);
  * the forms: save / delete / upload / acknowledge / host key of an unknown destination
    say so on the page; Upload now of one switched off; a host key confirmed, or refused
    with why; the backup passphrase set, removed, the two differing, one too short; the
    page's flash: one per browser, gone after FLASH_TTL_S, at most 100 kept, none without a
    browser; nothing of a secret in a page.

Run: python3 tests/history/test_history_archive_routes.py
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._optional import need

from ser2netweb.config import ConfigError
from ser2netweb.history.archive import crypto
from ser2netweb.web import auth
from ser2netweb.web.routes import archive as aroutes

PW = "archive-routes-pass-1"
CSRF = "archive-routes-csrf"
PASSPHRASE = "the routes' backup passphrase"
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIACcvun8UEaiHPvjyR7XSbSLzzYDHE0DcPXryLMF05jc"
UI = "/api/history/archive"


def config():
    return {"instance_id": "4157000000000006",
            "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                       "role": "admin", "pwd_version": 1}],
            "mappings": [{"id": "a00000000001", "name": "PLC-1", "enabled": False,
                          "serial": {"port": "/dev/s2n-arch-r1"}, "network": {"port": 47501}}]}  # fixed port: never started (disabled)


def sign_in(a):
    st, h, _ = a.call("POST", "/login", fields={"username": "admin", "password": PW,
                                                "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, st
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def ui(a, cookie, method, path, body=None, fields=None):
    hdrs = {"Cookie": cookie}
    if method != "GET":
        hdrs["X-CSRF-Token"] = CSRF
    st, h, text = a.call(method, path, json_body=body, fields=fields, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def form(a, cookie, path, **fields):
    """A form posted, then the page it redirects to: (status, the page's text)."""
    st, _b, h = ui(a, cookie, "POST", "/settings/archive/" + path, fields={"_csrf": CSRF,
                                                                         **fields})
    assert st == 303 and dict(h).get("location", "").endswith("/settings/archive"), (path, st)
    st, page, _ = ui(a, cookie, "GET", "/settings/archive")
    assert st == 200, st
    return page


def _add(a, **fields):
    data = {"name": "nas", "protocol": "folder", "folder": os.path.join(a.tmp, "out"),
            **fields}
    return a.loop.run_until_complete(a.state.archive.save_destination(data, user="admin"))


def test_calls(a, cookie):
    dest = _add(a)
    # Test connection of a saved destination: answered, audited; at most so many a minute
    for i in range(aroutes.TESTS_PER_MINUTE):
        st, doc, _ = ui(a, cookie, "POST", f"{UI}/{dest.id}/test")
        assert st == 200 and doc["ok"] and "can be written" in doc["detail"], (i, st, doc)
    st, doc, _ = ui(a, cookie, "POST", f"{UI}/{dest.id}/test")
    assert st == 429 and doc["error"] == "too_many", (st, doc)
    st, doc, _ = ui(a, cookie, "POST", f"{UI}/test", {"name": "x", "protocol": "folder",
                                                      "folder": os.path.join(a.tmp, "o2")})
    assert st == 429, "the limit is the user's, saved or not"
    audits = [r for r in a.state.read_audit() if r.get("action") == "archive_test"]
    assert len(audits) == aroutes.TESTS_PER_MINUTE and all(": ok" in r["detail"]
                                                          for r in audits), audits
    # Upload now of a destination switched off: 409, nothing asked
    a.loop.run_until_complete(a.state.archive.save_destination({"enabled": False}, dest.id))
    st, doc, _ = ui(a, cookie, "POST", f"{UI}/{dest.id}/upload")
    assert st == 409 and "switched off" in doc["detail"] and dest.id not in \
        a.state.archive._asked, (st, doc)
    # a host key body that is none; a destination that is no SFTP one
    for body in ({}, {"host_key": HOST_KEY, "more": 1}, ["x"]):
        st, doc, _ = ui(a, cookie, "PUT", f"{UI}/{dest.id}/host-key", body)
        assert st == 400 and doc["error"] == "invalid_request", (body, st, doc)
    st, doc, _ = ui(a, cookie, "PUT", f"{UI}/{dest.id}/host-key", {"host_key": HOST_KEY})
    assert st == 400 and "only an SFTP destination" in doc["detail"], (st, doc)
    assert a.state.archive.destination(dest.id).host_key == ""
    # a passphrase that is no text
    st, doc, _ = ui(a, cookie, "PUT", f"{UI}/passphrase", {"passphrase": 1234567890123})
    assert st == 400 and "is text" in doc["detail"], (st, doc)
    assert not a.state.config.history.archive.backup_secret
    # a preview of an unknown format: as text
    st, doc, _ = ui(a, cookie, "GET", f"{UI}/preview?format=nope&gzip=0&template=%7Bline%7D")
    assert st == 200 and doc["path"].endswith(".log") and doc["error"] == "", doc
    # a destination deleted while it was changed or deleted: 404; a change the write
    # refused: 400 with why
    arch = a.state.archive
    real_save, real_delete = arch.save_destination, arch.delete_destination

    async def gone(*_a, **_k):
        raise KeyError(dest.id)

    async def refused(*_a, **_k):
        raise ConfigError("config.json can't be written")

    try:
        arch.save_destination = gone
        st, doc, _ = ui(a, cookie, "PUT", f"{UI}/{dest.id}", {"name": "renamed"})
        assert st == 404 and doc["error"] == "not_found", (st, doc)
        arch.delete_destination = gone
        st, doc, _ = ui(a, cookie, "DELETE", f"{UI}/{dest.id}")
        assert st == 404 and doc["error"] == "not_found", (st, doc)
        arch.delete_destination = refused
        st, doc, _ = ui(a, cookie, "DELETE", f"{UI}/{dest.id}")
        assert st == 400 and "can't be written" in doc["detail"], (st, doc)
    finally:
        arch.save_destination, arch.delete_destination = real_save, real_delete
    assert arch.destination(dest.id).name == "nas", "nothing changed"
    a.loop.run_until_complete(arch.delete_destination(dest.id))
    print("calls: Test connection answered, audited and limited (429); Upload now of one "
          "off (409); host key bodies and kinds refused; a passphrase no text; a preview of "
          "an unknown format; deleted meanwhile (404), a write refused (400)  OK")


def test_forms(a, cookie):
    arch = a.state.archive
    unknown = "00000000000000ff"
    for path, extra in (("save", {"name": "x", "protocol": "folder"}), ("delete", {}),
                        ("upload", {}), ("acknowledge", {}), ("host-key",
                                                              {"host_key": HOST_KEY})):
        page = form(a, cookie, path, id=unknown, **extra)
        assert "No such archive destination." in page, path
    assert arch.settings.destinations == [], "nothing was added"
    # Upload now of a destination switched off
    dest = _add(a, enabled=False)
    page = form(a, cookie, "upload", id=dest.id)
    assert "nas is switched off." in page and dest.id not in arch._asked
    # a delete the write refused: said on the page, the destination kept
    real = arch.delete_destination

    async def refused(*_a, **_k):
        raise ConfigError("config.json can't be written now")

    arch.delete_destination = refused
    try:
        page = form(a, cookie, "delete", id=dest.id)
    finally:
        arch.delete_destination = real
    assert "config.json can&#39;t be written now" in page or \
        "config.json can't be written now" in page, page[-3000:]
    assert arch.destination(dest.id) is not None
    # the host key of an SFTP destination: refused with why, then confirmed
    sftp = a.loop.run_until_complete(arch.save_destination(
        {"name": "ssh", "protocol": "sftp", "host": "sftp.example", "username": "u",
         "credentials": {"password": "Sftp-Secret-Pw-1"}}, user="admin"))
    page = form(a, cookie, "host-key", id=sftp.id, host_key="not a key")
    assert "The SSH host key is not one" in page
    assert arch.destination(sftp.id).host_key == ""
    page = form(a, cookie, "host-key", id=sftp.id, host_key=HOST_KEY + " comment@host")
    assert "The host key of ssh was confirmed." in page, page[-3000:]
    assert arch.destination(sftp.id).host_key == HOST_KEY
    assert arch.destination(sftp.id).secret("password") == "Sftp-Secret-Pw-1", \
        "the same server: the password kept"
    assert "Sftp-Secret-Pw-1" not in page
    # the backup passphrase: the two differ, one too short, set, removed
    page = form(a, cookie, "passphrase", passphrase=PASSPHRASE, passphrase2=PASSPHRASE + "!")
    assert "The two passphrases differ." in page and not arch.settings.backup_secret
    page = form(a, cookie, "passphrase", passphrase="short", passphrase2="short")
    assert "The backup passphrase has" in page and not arch.settings.backup_secret
    if need("cryptography", what="encrypted configuration backups"):
        real_n = crypto.LOG2_N
        crypto.LOG2_N = 10
        try:
            page = form(a, cookie, "passphrase", passphrase=PASSPHRASE, passphrase2=PASSPHRASE)
        finally:
            crypto.LOG2_N = real_n
        assert "The backup passphrase was set." in page, page[-3000:]
        secret = arch.settings.backup_secret
        assert crypto.secret_problem(secret) is None and PASSPHRASE not in page
        assert PASSPHRASE not in json.dumps(a.state.config.to_dict())
        a.loop.run_until_complete(arch.save_destination({"backups": True}, dest.id))
    page = form(a, cookie, "passphrase", remove="1")
    assert "The backup passphrase was removed" in page
    assert not arch.settings.backup_secret and not arch.destination(dest.id).backups
    actions = [r.get("action") for r in a.state.read_audit()]
    assert "archive_host_key" in actions and actions.count("archive_passphrase") >= 1
    print("forms: unknown destinations said, Upload now of one off, a delete refused, a host "
          "key refused then confirmed (the password kept), the passphrase differing / short "
          "/ set / removed  OK")


def test_flash():
    f = aroutes._Flash()
    f.put("", "admin", ok="never kept")   # (no browser: nothing to give it to)
    assert f._items == {}
    f.put("b1", "admin", ok="saved")
    assert f.take("b1", "other") is None, "another user's"
    f.put("b1", "admin", ok="saved")
    assert f.take("b1", "admin")["ok"] == "saved" and f.take("b1", "admin") is None, "once"
    # one older than FLASH_TTL_S goes at the next put (and is never given)
    f.put("old", "admin", ok="old")
    f._items["old"]["at"] -= aroutes.FLASH_TTL_S + 1
    f.put("b2", "admin", ok="new")
    assert "old" not in f._items and "b2" in f._items
    f.put("old2", "admin", ok="old")
    f._items["old2"]["at"] -= aroutes.FLASH_TTL_S + 1
    assert f.take("old2", "admin") is None
    # at most 100 kept: the oldest go first
    for i in range(130):
        f.put(f"b{i:03d}", "admin", ok=str(i))
    assert len(f._items) == 100 and "b000" not in f._items and "b129" in f._items
    assert f.take("b129", "admin")["ok"] == "129"
    assert time.monotonic() - f._items["b100"]["at"] < aroutes.FLASH_TTL_S
    print("flash: none without a browser, another user's not given, once, gone after its "
          "time, at most 100  OK")


def main():
    with App(config()) as a:
        cookie = sign_in(a)
        test_calls(a, cookie)
        test_forms(a, cookie)
    test_flash()
    print("\nPASS: the archive destinations' page, forms and calls (edges)")


if __name__ == "__main__":
    main()
