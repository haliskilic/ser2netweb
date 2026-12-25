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
    browser; nothing of a secret in a page;
  * the form's lines: "these lines:" with none ticked is refused (an empty list would be
    every line) and stays chosen on the page shown again; a chosen line deleted since is
    offered, ticked and marked, so a save that changes something else keeps it; unticked
    it goes; the JSON call's [] is every line as before;
  * the form with another SFTP server: the key confirmed for the old one is not kept as
    the new one's (it is confirmed for the new one, on the page or in the form before the
    save); the same server keeps it;
  * Test connection's limit is said in the page's language; the page looks for the
    cryptography package off the event loop; OpenAPI and the REST guides name every state a
    destination's status can have, and its waiting lines and last backup.

Run: python3 tests/history/test_history_archive_routes.py
"""
import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._formsubmit import Form
from tests._optional import need

from ser2netweb.config import ConfigError
from ser2netweb.history.archive import crypto
from ser2netweb.web import auth
from ser2netweb.web.routes import archive as aroutes

PW = "archive-routes-pass-1"
CSRF = "archive-routes-csrf"
PASSPHRASE = "the routes' backup passphrase"
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIACcvun8UEaiHPvjyR7XSbSLzzYDHE0DcPXryLMF05jc"
OTHER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
UI = "/api/history/archive"
PLC, GW = "m-a00000000001", "m-a00000000002"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def config():
    return {"instance_id": "4157000000000006",
            "users": [{"username": "admin", "password_hash": auth.hash_password(PW),
                       "role": "admin", "pwd_version": 1}],
            # (fixed ports: never started, disabled)
            "mappings": [{"id": "a00000000001", "name": "PLC-1", "enabled": False,
                          "serial": {"port": "/dev/s2n-arch-r1"}, "network": {"port": 47501}},
                         {"id": "a00000000002", "name": "GW-2", "enabled": False,
                          "serial": {"port": "/dev/s2n-arch-r2"}, "network": {"port": 47502}}]}


# what the test of a folder can say (Windows: os.access() tells nothing about a folder)
WRITABLE = "shows at the first upload" if sys.platform == "win32" else "can be written"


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
        assert st == 200 and doc["ok"] and WRITABLE in doc["detail"], (i, st, doc)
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


def _archive_form(page):
    """The destination's form of a page, as a browser has it (tests/_formsubmit.py)."""
    return Form(page[page.index('action="/settings/archive/save"') - 40:])


def _boxes(page):
    """The form's line boxes: {key: ticked}, and which of the two choices is chosen."""
    f = _archive_form(page).form
    lines = {e.attrs["value"]: "checked" in e.attrs for e in f.walk()
             if e.attrs.get("name") == "lines"}
    mode = [e.attrs["value"] for e in f.walk()
            if e.attrs.get("name") == "lines_mode" and "checked" in e.attrs]
    return lines, mode


def _save(a, cookie, fields):
    """The form posted (`fields`: (name, value) pairs, as a browser sends them): (status,
    the page's text)."""
    st, page, _ = ui(a, cookie, "POST", "/settings/archive/save", fields=fields)
    return st, page


def _changed(fields, **changes):
    """A form's data with some of its fields changed (None: left out)."""
    out = [(k, v) for k, v in fields if k not in changes]
    return out + [(k, v) for k, v in changes.items() if v is not None]


def _new_destination(a, cookie):
    """The form of a new folder destination filled in, no other destination there."""
    for old in list(a.state.archive.settings.destinations):
        a.loop.run_until_complete(a.state.archive.delete_destination(old.id))
    st, page, _ = ui(a, cookie, "GET", "/settings/archive/new?protocol=folder")
    assert st == 200 and _boxes(page) == ({PLC: False, GW: False}, ["all"]), _boxes(page)
    return _changed(_archive_form(page).data(), name="off-host",
                    folder_local=os.path.join(a.tmp, "off-host"))


def test_no_line_chosen(a, cookie):
    """"these lines:" with none ticked: refused with why, nothing saved (an empty list is
    every line), the choice as it was."""
    arch, new = a.state.archive, _new_destination(a, cookie)
    st, page = _save(a, cookie, _changed(new, lines_mode="chosen"))
    assert st == 400 and arch.settings.destinations == [], \
        (st, [d.lines for d in arch.settings.destinations])
    assert "Tick at least one line, or choose “every line”." in page, page[-3000:]
    assert _boxes(page) == ({PLC: False, GW: False}, ["chosen"]), _boxes(page)
    assert dict(_archive_form(page).data())["name"] == "off-host", "what was typed is kept"
    st, page, _ = ui(a, cookie + "; ser2net_lang=tr", "POST", "/settings/archive/save",
                     fields=_changed(new, lines_mode="chosen"))
    assert st == 400 and "En az bir hat işaretle ya da “her hat” seçeneğini seç." in page, st
    assert arch.settings.destinations == [], arch.settings.destinations
    print("the form's lines: \"these lines:\" with none ticked refused, never every line  OK")


def test_chosen_line_deleted(a, cookie):
    """One line chosen; its mapping is deleted later: the form offers it still, ticked and
    marked, and a save that changes only the name keeps it - never "every line"."""
    arch, new = a.state.archive, _new_destination(a, cookie)
    st, _page = _save(a, cookie, [*_changed(new, lines_mode="chosen"), ("lines", PLC)])
    (d,) = arch.settings.destinations
    assert st == 303 and d.lines == [PLC], (st, d.lines)
    kept = list(a.state.config.mappings)
    a.state.config.mappings = [m for m in kept if m.id != PLC[2:]]
    try:
        st, page, _ = ui(a, cookie, "GET", f"/settings/archive/{d.id}")
        assert st == 200 and _boxes(page) == ({GW: False, PLC: True}, ["chosen"]), _boxes(page)
        label = page.split(f'name="lines" value="{PLC}"', 1)[1].split("</label>", 1)[0]
        assert ">deleted</span>" in label, label
        shown = _archive_form(page).data()
        st, _page = _save(a, cookie, _changed(shown, name="off-host 2"))
        d = arch.destination(d.id)
        assert st == 303 and (d.name, d.lines) == ("off-host 2", [PLC]), (st, d.name, d.lines)
        # ... and next to another line ticked too, one that is deleted while the form is open
        # (its history is there still)
        os.makedirs(os.path.join(a.state.history.folder, GW))
        a.state.config.mappings = []
        st, _page = _save(a, cookie, [*shown, ("lines", GW)])
        assert st == 303 and arch.destination(d.id).lines == [PLC, GW], arch.destination(d.id)
        # unticked, the gone ones go; all of them unticked: refused, they are offered still
        st, page, _ = ui(a, cookie, "GET", f"/settings/archive/{d.id}")
        assert _boxes(page) == ({PLC: True, GW: True}, ["chosen"]), _boxes(page)
        rest = [(k, v) for k, v in _archive_form(page).data() if k != "lines"]
        st, page = _save(a, cookie, rest)
        assert st == 400 and arch.destination(d.id).lines == [PLC, GW], (st, page[-2000:])
        assert _boxes(page) == ({PLC: False, GW: False}, ["chosen"]), _boxes(page)
        st, _page = _save(a, cookie, [*rest, ("lines", GW)])
        assert st == 303 and arch.destination(d.id).lines == [GW], arch.destination(d.id)
    finally:
        a.state.config.mappings = kept
    # a key no line has: not a choice (the others go on)
    st, _page = _save(a, cookie, [*rest, ("lines", PLC), ("lines", "nonsense")])
    assert st == 303 and arch.destination(d.id).lines == [PLC], arch.destination(d.id)
    # "every line" is every line, and so is the JSON call's [] (as documented)
    st, _page = _save(a, cookie, _changed([*rest, ("lines", PLC)], lines_mode="all"))
    assert st == 303 and arch.destination(d.id).lines == [], arch.destination(d.id)
    a.loop.run_until_complete(arch.save_destination({"lines": [PLC]}, d.id))
    st, doc, _ = ui(a, cookie, "PUT", f"{UI}/{d.id}", {"lines": []})
    assert st == 200 and doc["lines"] == [], (st, doc)
    a.loop.run_until_complete(arch.delete_destination(d.id))
    print("the form's lines: a chosen line deleted since is offered, marked and kept until "
          "it is unticked; the JSON call's [] is every line  OK")


def test_host_key_of_another_server(a, cookie):
    arch = a.state.archive
    pw = "Sftp-Secret-Pw-2"
    d = a.loop.run_until_complete(arch.save_destination(
        {"name": "moved nas", "protocol": "sftp", "host": "old-nas.example",
         "username": "arch", "credentials": {"password": pw}, "host_key": HOST_KEY},
        user="admin"))

    def shown():
        st, page, _ = ui(a, cookie, "GET", f"/settings/archive/{d.id}")
        assert st == 200, st
        return _archive_form(page).data()

    # the same server: its key stays, whatever else changes
    st, _p = _save(a, cookie, _changed(shown(), schedule="daily"))
    now = arch.destination(d.id)
    assert st == 303 and (now.schedule, now.host_key) == ("daily", HOST_KEY), (st, now)
    # another server, or another port of it: no key is confirmed for that one yet
    for change in ({"host": "new-nas.example"}, {"port": "2222"}):
        st, _p = _save(a, cookie, _changed(shown(), cred_password=pw, **change))
        now = arch.destination(d.id)
        assert st == 303 and now.host_key == "", (change, st, now.host_key)
        # (so confirming the one it shows needs no password typed again)
        st, doc, _ = ui(a, cookie, "PUT", f"{UI}/{d.id}/host-key", {"host_key": OTHER_KEY})
        assert st == 200 and arch.destination(d.id).host_key == OTHER_KEY, (change, st, doc)
        a.loop.run_until_complete(arch.save_destination(
            {"host": "old-nas.example", "port": 0, "host_key": HOST_KEY,
             "credentials": {"password": pw}}, d.id))
    # a key confirmed in the form (Test connection, before the save) is the new server's:
    # another one, or the same one (the same server under its new name)
    for key in (OTHER_KEY, HOST_KEY):
        st, _p = _save(a, cookie, _changed(shown(), cred_password=pw, host="new-nas.example",
                                           host_key=key, host_key_confirmed="1"))
        now = arch.destination(d.id)
        assert st == 303 and (now.host, now.host_key) == ("new-nas.example", key), (st, now)
        a.loop.run_until_complete(arch.save_destination(
            {"host": "old-nas.example", "host_key": HOST_KEY,
             "credentials": {"password": pw}}, d.id))
    a.loop.run_until_complete(arch.delete_destination(d.id))
    print("the form with another SFTP server or port: the old server's confirmed key is not "
          "kept for it; one confirmed in the form is  OK")


def test_page_texts_and_states(a, cookie):
    # Test connection's limit in the page's language
    dest = _add(a, name="limited")
    calls, limit = [], aroutes.TESTS_PER_MINUTE
    aroutes.TESTS_PER_MINUTE = 0
    try:
        for lang in ("", "; ser2net_lang=tr"):
            for path, body in ((f"{UI}/{dest.id}/test", None),
                               (f"{UI}/test", {"name": "x", "protocol": "folder",
                                               "folder": os.path.join(a.tmp, "o3")})):
                st, doc, _ = ui(a, cookie + lang, "POST", path, body)
                assert st == 429 and doc["error"] == "too_many", (st, doc)
                calls.append(doc["detail"])
    finally:
        aroutes.TESTS_PER_MINUTE = limit
    assert calls == ["at most 0 tests a minute"] * 2 + ["dakikada en çok 0 sınama"] * 2, calls
    a.loop.run_until_complete(a.state.archive.delete_destination(dest.id))
    # the page's look for the cryptography package (its first import) in a worker thread
    real, where = crypto.missing, []

    def missing():
        where.append(threading.current_thread() is threading.main_thread())
        return real()

    crypto.missing = missing
    try:
        st, _page, _ = ui(a, cookie, "GET", "/settings/archive")
    finally:
        crypto.missing = real
    assert st == 200 and where == [False], (st, where)
    print("Test connection's limit in the page's language; the cryptography package looked "
          "for off the event loop  OK")


def test_states_documented():
    """Every state and the fields a destination's status has, in OpenAPI and in the REST
    guide (both languages)."""
    with open(os.path.join(ROOT, "ser2netweb", "web", "templates", "archive.html"),
              encoding="utf-8") as fh:
        labels = re.search(r"set state_labels = \{(.*?)\} %\}", fh.read(), re.S)
    assert labels, "the page's texts of the states"
    states = set(re.findall(r"'([a-z-]+)':", labels.group(1)))
    assert {"idle", "ok", "waiting", "partial", "off"} <= states and len(states) == 9, states
    spec = aroutes.openapi_schemas()["ArchiveDestination"]["properties"]["status"]
    where = {"OpenAPI": spec["description"]}
    for name in ("docs/user-guide/rest-api.md", "docs/tr/kilavuz/rest-api.md"):
        with open(os.path.join(ROOT, *name.split("/")), encoding="utf-8") as fh:
            text = fh.read()
        where[name] = text[text.index("`state`: idle"):][:1500]
    for name, text in where.items():
        first = text[text.index("idle"):text.index("last_ok")]
        listed = set(re.findall(r"[a-z]+(?:-[a-z]+)?", first))
        assert states <= listed, f"{name}: no {sorted(states - listed)}"
        for field in ("waiting", "backup_at"):
            assert field in text[text.index("last_ok"):], f"{name}: no field {field}"
    print("the states and fields of a destination's status: all in OpenAPI and in the REST "
          "guides  OK")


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
        test_no_line_chosen(a, cookie)
        test_chosen_line_deleted(a, cookie)
        test_host_key_of_another_server(a, cookie)
        test_page_texts_and_states(a, cookie)
    test_states_documented()
    test_flash()
    print("\nPASS: the archive destinations' page, forms and calls (edges)")


if __name__ == "__main__":
    main()
