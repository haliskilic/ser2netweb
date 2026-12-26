"""The archive destinations in the web layer (ser2netweb/web/routes/archive.py): the REST
API under /api/v1/history/archive, the page's calls under /api/history/archive, the page
/settings/archive and its forms, Settings -> Traffic history's summary. In this process
(tests/_asgi.py).

Checked:
  * admins only: reading the destinations for an admin token or an admin's session;
    changing, testing or running one (add, change, delete, host key, passphrase, Test
    connection, Upload now) for an admin's session only: 403 for every token, an admin's
    too; operator and viewer tokens and sessions, and a token with the scope History: read,
    get 403 for everything; the page's forms without their CSRF token are refused;
  * secrets (password, private key, secret key) never in an answer, a page, the audit log
    or the log: REDACTED where set; a PUT or a form that sends them blank or REDACTED keeps
    them, null (or "forget") removes them; config.json keeps them (like other secrets);
    the backup passphrase is kept nowhere, only the key it gives, never answered;
  * add / change / delete / Upload now / host key / passphrase, each audited;
  * validation: plain FTP without the tick, a template that is none, the backups tick
    without a passphrase (400, nothing written); a form's error keeps what was typed but
    the secrets;
  * the preview of a file name; OpenAPI describes every call; /info has history-archive;
    /metrics has the destinations; the notification events archive_failing and
    archive_behind are offered and off by default;
  * (#294) the reasons with a text in the page's language (the SSH host key ones) are shown
    in it: the archive page's status, Settings' summary, a Test connection's answer to the
    page; the REST API's status keeps the English;
  * Settings' summary warns of a destination some of whose lines fail or are about to drop
    history; the session search offers every recorded kind of a CAN session.

Run: python3 tests/history/test_history_archive_web.py
"""
import json
import os
import re
import time

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies

from ser2netweb.config import NOTIFY_DEFAULT_EVENTS, NOTIFY_EVENTS, REDACTED
from ser2netweb.history.archive import crypto
from ser2netweb.history.archive import protocols as P
from ser2netweb.web import auth
from ser2netweb.web.routes import archive as aroutes

PW = "archive-admin-pass-1"
CSRF = "archive-web-csrf"
SECRET = "Top-Secret-Archive-Pw-917"
KEY_SECRET = "-----BEGIN OPENSSH PRIVATE KEY-----\nnot-a-real-key-31337\n-----END OPENSSH PRIVATE KEY-----"
S3_SECRET = "s3-Secret-Key-55aa"
PASSPHRASE = "the backup passphrase 42"
TOKENS = {"admin": "s2n_archive_admin_legacy_token", "operator": "s2n_archive_operator_token",
          "viewer": "s2n_archive_viewer_token", "reader": "s2n_archive_read_scope_token"}
MID = "a00000000001"
with open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                       "ser2netweb", "locale", "tr.json"), encoding="utf-8") as _fh:
    TR = json.load(_fh)


def config():
    def user(name, role):
        return {"username": name, "password_hash": auth.hash_password(PW), "role": role,
                "pwd_version": 1}

    return {
        "instance_id": "4157000000000004",
        "users": [user("admin", "admin"), user("op", "operator"), user("view", "viewer")],
        "api_token_hash": auth.hash_token(TOKENS["admin"]), "api_token_role": "admin",
        "api_tokens": [
            {"id": "00000000000000d1", "name": "viewer", "sha256": auth.hash_token(TOKENS["viewer"]),
             "role": "viewer", "created": 1700000000, "expires": 0},
            {"id": "00000000000000d2", "name": "operator",
             "sha256": auth.hash_token(TOKENS["operator"]), "role": "operator",
             "created": 1700000000, "expires": 0}],
        "scoped_api_tokens": [
            {"id": "00000000000000e1", "name": "collector",
             "sha256": auth.hash_token(TOKENS["reader"]), "scope": "history-read",
             "created": 1700000000, "expires": 0}],
        "mappings": [{"id": MID, "name": "PLC-1", "enabled": False,
                      "serial": {"port": "/dev/s2n-arch-w1"}, "network": {"port": 47401}}]}


def api(a, method, path, token=None, body=None):
    hdrs = {"Authorization": f"Bearer {token}"} if token else {}
    st, h, text = a.call(method, path, json_body=body, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def sign_in(a, user):
    st, h, _ = a.call("POST", "/login", fields={"username": user, "password": PW, "_csrf": CSRF},
                      headers={"Cookie": f"ser2net_csrf={CSRF}"})
    assert st == 303, (user, st)
    return f"ser2net_csrf={CSRF}; ser2net_session={cookies(h)['ser2net_session'][0]}"


def ui(a, cookie, method, path, body=None, fields=None, csrf=True):
    hdrs = {"Cookie": cookie}
    if method != "GET" and csrf:
        hdrs["X-CSRF-Token"] = CSRF
    st, h, text = a.call(method, path, json_body=body, fields=fields, headers=hdrs)
    try:
        return st, json.loads(text), h
    except ValueError:
        return st, text, h


def no_secret(text, where):
    for s in (SECRET, "not-a-real-key-31337", S3_SECRET, PASSPHRASE):
        assert s not in text, f"{s!r} in {where}"


def audit_text(a):
    return "\n".join(json.dumps(r) for r in a.state.read_audit())


def test_access(a, sessions):
    body = {"name": "nas", "protocol": "folder", "folder": os.path.join(a.tmp, "out")}
    for who in ("operator", "viewer", "reader"):
        st, doc, _ = api(a, "GET", "/api/v1/history/archive", TOKENS[who])
        assert st == 403, (who, st, doc)
        st, doc, _ = api(a, "POST", "/api/v1/history/archive", TOKENS[who], body)
        assert st == 403, (who, st, doc)
    st, doc, _ = api(a, "GET", "/api/v1/history/archive")
    assert st == 401, st
    # everything that changes, tests or runs a destination: no token, an admin's neither
    for method, path, name in aroutes.CALLS:
        if name in aroutes.READS:
            continue
        path = "/api/v1/history/archive" + path.replace("{id}", "00000000000000ff")
        for who in ("admin", "operator", "reader"):
            st, doc, _ = api(a, method, path, TOKENS[who], body)
            assert st == 403 and doc["error"] == "forbidden", (who, method, path, st, doc)
    for who in ("op", "view"):
        st, doc, _ = ui(a, sessions[who], "GET", "/api/history/archive")
        assert st == 403, (who, st)
        st, page, _ = ui(a, sessions[who], "GET", "/settings/archive")
        assert st == 403, (who, st)
        st, _p, _ = ui(a, sessions[who], "POST", "/settings/archive/save",
                       fields={"_csrf": CSRF, **body})
        assert st == 403, (who, st)
    st, doc, _ = ui(a, sessions["admin"], "POST", "/api/history/archive", body, csrf=False)
    assert st == 403 and "CSRF" in str(doc), "the page's calls need the CSRF header"
    st, _p, _ = ui(a, sessions["admin"], "POST", "/settings/archive/save",
                   fields={**body, "_csrf": "wrong"})
    assert st == 403, st
    assert not a.state.config.history.archive.destinations, "nothing was added"
    st, doc, _ = api(a, "GET", "/api/v1/history/archive", TOKENS["admin"])
    assert st == 200 and doc["destinations"] == [] and not doc["backup_passphrase"], doc
    assert [p["name"] for p in doc["protocols"]] == ["folder", "sftp", "ftps", "ftp", "smb",
                                                      "webdav", "s3"]
    assert "{line}" in doc["default_template"] and "seq" in doc["fields"]
    st, doc, _ = ui(a, sessions["admin"], "GET", "/api/history/archive")
    assert st == 200, st
    print("access: admins only; changes, tests and uploads an admin's session's only (403 for "
          "every token, an admin's too); reads also an admin token; CSRF on the forms and "
          "calls  OK")


def test_secrets_and_changes(a, sessions):
    admin = TOKENS["admin"]   # (reads only)
    cookie = sessions["admin"]

    def change(method, path, payload=None):
        """A change, as the page's script makes it: an admin's session."""
        return ui(a, cookie, method, "/api/history/archive" + path, payload)

    body = {"name": "sftp box", "protocol": "sftp", "host": "sftp.example", "username": "arch",
            "folder": "up", "credentials": {"password": SECRET, "ssh_key": KEY_SECRET},
            "format": "jsonl", "template": "{node}/{line}_{seq}.{ext}"}
    st, doc, _ = change("POST", "", body)
    assert st == 201, (st, doc)
    did = doc["id"]
    assert doc["credentials"] == {"password": REDACTED, "ssh_key": REDACTED,
                                  "ssh_key_passphrase": "", "secret_key": ""}, doc
    no_secret(json.dumps(doc), "the POST answer")
    stored = a.state.config.history.archive.get(did)
    assert stored.secret("password") == SECRET and stored.secret("ssh_key") == KEY_SECRET
    with open(a.state.store.path, encoding="utf-8") as fh:
        assert SECRET in fh.read(), "config.json keeps it, as the other secrets"
    # a GET -> PUT round trip keeps the secrets (REDACTED sent back), "" too
    st, doc, _ = api(a, "GET", f"/api/v1/history/archive/{did}", admin)
    no_secret(json.dumps(doc), "GET one")
    doc.pop("status")
    for k in ("id", "where", "host_key_fingerprint"):
        doc.pop(k, None)
    doc["schedule"] = "daily"
    st, doc2, _ = change("PUT", f"/{did}", doc)
    assert st == 200 and doc2["schedule"] == "daily", (st, doc2)
    assert a.state.config.history.archive.get(did).secret("password") == SECRET
    st, doc2, _ = change("PUT", f"/{did}", {"credentials": {"password": "",
                                                            "ssh_key": None}})
    stored = a.state.config.history.archive.get(did)
    assert stored.secret("password") == SECRET and not stored.secret("ssh_key"), stored
    assert doc2["credentials"]["ssh_key"] == "", doc2
    # another host: its host key is to be confirmed again
    st, doc2, _ = change("PUT", f"/{did}/host-key", {
        "host_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"})
    assert st == 200 and doc2["host_key_fingerprint"].startswith("SHA256:"), (st, doc2)
    # a stored secret goes only to the destination it was saved for: another server, port,
    # account or folder (in a test or an edit) needs it typed again
    for other in ({"host": "attacker.example"}, {"port": 2222}, {"username": "other"},
                  {"folder": "elsewhere"}, {"protocol": "ftps"}, {"plain_trusted": True}):
        st, doc2, _ = change("POST", "/test", {"id": did, **other})
        assert st == 400 and "type the password" in doc2["detail"], (other, st, doc2)
        st, doc2, _ = change("PUT", f"/{did}", other)
        assert st == 400 and "type the password" in doc2["detail"], (other, st, doc2)
    assert a.state.config.history.archive.get(did).host == "sftp.example"
    st, doc2, _ = change("PUT", f"/{did}", {"host": "other.example",
                                            "credentials": {"password": SECRET}})
    assert st == 200 and doc2["host_key"] == "", "another server: confirm again"
    st, doc2, _ = change("PUT", f"/{did}/host-key", {"host_key": "not a key"})
    assert st == 400, st
    # validation: nothing written
    absx = os.path.abspath(os.sep + "x")   # (a full path of this system: D:\\x on Windows)
    for bad, word in (({"protocol": "ftp", "host": "h", "name": "f"}, "trust this network"),
                      ({"protocol": "folder", "folder": absx, "name": "t", "template": "{x}"},
                       "not a field"),
                      ({"protocol": "folder", "folder": absx, "name": "b", "backups": True},
                       "passphrase"),
                      ({"protocol": "folder", "folder": "relative", "name": "r"}, "full path"),
                      ({"protocol": "s3", "url": "https://s3.example", "bucket": "Bad_Bucket",
                        "name": "s", "username": "k", "credentials": {"secret_key": "x"}},
                       "bucket"),
                      ({"protocol": "folder", "folder": absx, "name": "u", "nope": 1},
                       "Not a setting"),
                      ({"protocol": "folder", "folder": absx, "name": "sftp box"}, "called")):
        st, doc, _ = change("POST", "", bad)
        assert st == 400 and word in doc.get("detail", ""), (bad, st, doc)
    assert len(a.state.config.history.archive.destinations) == 1
    # test, upload, preview
    st, doc, _ = change("POST", f"/{did}/upload")
    assert st == 202 and doc["started"], (st, doc)
    st, doc, _ = api(a, "GET", "/api/v1/history/archive/preview?template=%7Bnode%7D/%7Bline%7D"
                     "_%7Bstart%7D.%7Bext%7D&format=csv&gzip=1", admin)
    assert st == 200 and doc["path"].endswith(".csv.gz") and "/PLC-1_" in doc["path"], doc
    assert doc["changes"] and not doc["error"]
    st, doc, _ = api(a, "GET", "/api/v1/history/archive/preview?template=%7Bbad%7D", admin)
    assert st == 200 and doc["error"] and not doc["path"], doc
    st, doc, _ = change("POST", "/test", {"id": did, "protocol": "folder", "name": "t",
                                          "folder": "relative", "credentials": None})
    assert st == 200 and not doc["ok"] and "full path" in doc["detail"], doc
    st, doc, _ = change("POST", "/test", {"protocol": "folder", "name": "t",
                                          "folder": os.path.join(a.tmp, "t1")})
    assert st == 200 and doc["ok"], doc
    # every test audited; at most 6 a minute for a user
    assert "archive_test" in audit_text(a) and "(not saved)" not in audit_text(a)
    codes = [change("POST", "/test", {"protocol": "folder", "name": f"t{n}",
                                      "folder": os.path.join(a.tmp, "t1")})[0]
             for n in range(6)]
    assert codes == [200] * 5 + [429], codes
    # the passphrase: only its key kept, never answered
    real = crypto.LOG2_N
    crypto.LOG2_N = 10
    try:
        st, doc, _ = change("PUT", "/passphrase", {"passphrase": "short"})
        assert st == 400, st
        if crypto.missing() is None:
            st, doc, _ = change("PUT", "/passphrase", {"passphrase": PASSPHRASE})
            assert st == 200 and doc == {"backup_passphrase": True}, (st, doc)
            secret = a.state.config.history.archive.backup_secret
            assert set(secret) == {"v", "kdf", "salt", "log2_n", "r", "p", "public", "auth"}, \
                "only the public key and the authentication key are kept"
            st, doc, _ = api(a, "GET", "/api/v1/history/archive", admin)
            assert doc["backup_passphrase"] and secret["public"] not in json.dumps(doc)
            assert secret["auth"] not in json.dumps(doc), "the keys are never listed"
            st, doc, _ = change("PUT", f"/{did}", {"backups": True})
            assert st == 200 and doc["backups"], doc
            # no recovery key any more (T1): its calls are gone
            st, _doc, _ = change("POST", "/recovery-key", {"passphrase": PASSPHRASE})
            assert st in (404, 405), st
            st, page, _ = ui(a, sessions["admin"], "GET", "/settings/archive")
            assert "recovery" not in page.lower(), "no recovery key on the page"
    finally:
        crypto.LOG2_N = real
    # a failing line's own back-off is on the page and in the status
    import time as _time
    a.state.archive._st(did)["line_errors"] = {
        "m-a00000000001": {"failures": 2, "error": "boom", "next_try": _time.time() + 120,
                           "retry_at": _time.monotonic() + 120}}
    st, page, _ = ui(a, sessions["admin"], "GET", "/settings/archive")
    assert st == 200 and "boom" in page and "tried again in" in page, st
    st, doc, _ = api(a, "GET", f"/api/v1/history/archive/{did}", admin)
    assert "m-a00000000001" in doc["status"]["line_next_try"], doc["status"]
    a.state.archive._st(did)["line_errors"] = {}
    # the page and the settings page: the secrets never there
    for path in ("/settings/archive", f"/settings/archive/{did}", "/settings",
                 "/settings/archive/new?protocol=s3"):
        st, page, _ = ui(a, sessions["admin"], "GET", path)
        assert st == 200, (path, st)
        no_secret(page, path)
    st, page, _ = ui(a, sessions["admin"], "GET", f"/settings/archive/{did}")
    assert "•••••• (unchanged)" in page and "sftp box" in page
    # the formats titled in the page's language (3.6.1)
    st, page, _ = ui(a, sessions["admin"] + "; ser2net_lang=tr", "GET",
                     "/settings/archive/new?protocol=s3")
    assert ">Ham arşiv (.zip)</option>" in page and ">Metin (iz kaydı biçimi)</option>" in page
    # a changed host key is confirmed only in the destination's form, never in one click
    st_ = a.state.archive._st(did)
    for changed in (False, True):
        st_.update(state="host-key", host_key={"key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqq"
                                               "nkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
                                               "fingerprint": "SHA256:x", "changed": changed})
        st, page, _ = ui(a, sessions["admin"], "GET", "/settings/archive")
        assert ("/settings/archive/host-key" in page) == (not changed), changed
    st_.update(state="idle", host_key=None)
    st, page, _ = ui(a, sessions["admin"], "GET", "/settings")
    assert "/settings/archive/" + did in page and "Archive destinations…" in page
    # audited, without secrets; never logged
    text = audit_text(a)
    for action in ("archive_upload", "archive_add", "archive_change", "archive_host_key",
                   "archive_passphrase"):
        assert action in text, action
    no_secret(text, "the audit log")
    no_secret("\n".join(a.lines), "the log")
    st, doc, _ = change("DELETE", f"/{did}")
    assert st == 200 and doc == {"deleted": did}, doc
    assert "archive_delete" in audit_text(a)
    assert api(a, "GET", f"/api/v1/history/archive/{did}", admin)[0] == 404
    print("secrets: REDACTED in answers and pages, kept on blank / REDACTED, removed on null; "
          "never in the audit log or the log; changes audited; validation  OK")


def test_forms(a, sessions):
    cookie = sessions["admin"]
    out = os.path.join(a.tmp, "form-out")
    fields = {"_csrf": CSRF, "name": "share", "protocol": "smb", "host": "files.example",
              "dest_username": "arch", "cred_password": SECRET,
              "folder_smb": "archive/ser2netweb",
              "folder_local": "/ignored", "format": "csv", "can_format": "asc", "gzip": "1",
              "enabled": "1", "schedule": "segment", "template": "{line}/{start}.{ext}",
              "lines_mode": "chosen", "lines": f"m-{MID}"}
    st, _page, h = ui(a, cookie, "POST", "/settings/archive/save", fields=fields)
    assert st == 303 and dict(h).get("location", "").endswith("/settings/archive"), (st, h)
    dests = a.state.config.history.archive.destinations
    assert len(dests) == 1 and dests[0].folder == "archive/ser2netweb", dests
    d = dests[0]
    assert (d.protocol, d.schedule, d.format, d.can_format, d.gzip, d.lines) == (
        "smb", "segment", "csv", "asc", True, [f"m-{MID}"]), d
    assert d.secret("password") == SECRET and d.enabled
    st, page, _ = ui(a, cookie, "GET", "/settings/archive")
    assert "The archive destination share was added." in page, "the flash"
    no_secret(page, "the page after a save")
    # an edit that leaves the password blank keeps it; "forget" removes it
    edit = {**fields, "id": d.id, "cred_password": "", "schedule": "hourly"}
    st, _p, _ = ui(a, cookie, "POST", "/settings/archive/save", fields=edit)
    assert st == 303 and a.state.config.history.archive.get(d.id).secret("password") == SECRET
    assert a.state.config.history.archive.get(d.id).schedule == "hourly"
    st, page, _ = ui(a, cookie, "POST", "/settings/archive/save",
                     fields={**edit, "forget_secrets": "1"})
    assert st == 400 and "SMB needs a user name and a password" in page, st
    assert a.state.config.history.archive.get(d.id).secret("password") == SECRET
    st, _p, _ = ui(a, cookie, "POST", "/settings/archive/save",
                   fields={**edit, "forget_secrets": "1", "cred_password": "New-Smb-Pw-2"})
    assert st == 303 and a.state.config.history.archive.get(d.id).secret("password") == \
        "New-Smb-Pw-2", "forgotten, and the one typed kept"
    # another server in the form: the password typed again, or refused
    st, page, _ = ui(a, cookie, "POST", "/settings/archive/save",
                     fields={**edit, "host": "evil.example"})
    assert st == 400 and "type the password" in page, st
    assert a.state.config.history.archive.get(d.id).host == "files.example"
    # a refused form: 400, what was typed shown again, never the secrets
    bad = {**fields, "name": "plain", "protocol": "ftp", "host": "ftp.example",
           "folder_remote": "in", "cred_password": SECRET}
    st, page, _ = ui(a, cookie, "POST", "/settings/archive/save", fields=bad)
    assert st == 400 and "trust this network" in page and "ftp.example" in page, st
    assert "type them once more" in page
    no_secret(page, "a refused form")
    assert len(a.state.config.history.archive.destinations) == 1
    # folder: Upload now, Delete
    st, _p, _ = ui(a, cookie, "POST", "/settings/archive/save", fields={
        "_csrf": CSRF, "name": "local", "protocol": "folder", "folder_local": out,
        "format": "text", "can_format": "candump", "schedule": "daily", "enabled": "1",
        "template": "{line}_{seq}.{ext}", "lines_mode": "all"})
    assert st == 303, st
    local = next(x for x in a.state.config.history.archive.destinations if x.name == "local")
    assert local.folder == out and local.lines == [] and not local.gzip
    st, _p, _ = ui(a, cookie, "POST", "/settings/archive/upload",
                   fields={"_csrf": CSRF, "id": local.id})
    assert st == 303 and local.id in a.state.archive._asked
    st, _p, _ = ui(a, cookie, "POST", "/settings/archive/delete",
                   fields={"_csrf": CSRF, "id": local.id})
    assert st == 303 and a.state.config.history.archive.get(local.id) is None
    st, page, _ = ui(a, cookie, "GET", "/settings/archive")
    assert "was deleted" in page
    print("forms: add, edit keeps / forgets the secrets, a refused form keeps what was typed "
          "(not the secrets), Upload now, Delete  OK")


def test_api_docs_metrics_events(a):
    st, spec, _ = api(a, "GET", "/api/v1/openapi.json")
    paths = spec["paths"]
    for method, path, _name in aroutes.CALLS:
        assert method.lower() in paths["/history/archive" + path], (method, path)
    assert "ArchiveDestination" in spec["components"]["schemas"]
    st, info, _ = api(a, "GET", "/api/v1/info", TOKENS["viewer"])
    assert "history-archive" in info["features"] and info["api"] == "1.15.0", info
    a.loop.run_until_complete(a.state.archive.save_destination(
        {"name": "m", "protocol": "folder", "folder": os.path.join(a.tmp, "m")}))
    st, text, _ = api(a, "GET", "/api/v1/metrics", TOKENS["admin"])
    assert st == 200, st
    assert 'ser2net_archive_up{destination="' in text and 'name="m"' in text, text[-2000:]
    assert "# HELP ser2net_archive_files_total" in text and "ser2net_archive_failures{" in text
    assert {"archive_failing", "archive_behind"} <= set(NOTIFY_EVENTS)
    assert not {"archive_failing", "archive_behind"} & set(NOTIFY_DEFAULT_EVENTS)
    print("OpenAPI describes every archive call; /info has history-archive; /metrics; the "
          "notification events, off by default  OK")


def test_missed_acknowledged(a, sessions):
    """3.6.1: the warning of records dropped before they were sent stays over a restart
    until an admin acknowledges it (the page's form, the page's call; an admin's web session
    only, CSRF, audited with the number); the count stays in the status and the metrics,
    and a new drop shows the warning again."""
    from ser2netweb.history.archive import manager as am

    admin = sessions["admin"]
    d = a.loop.run_until_complete(a.state.archive.save_destination(
        {"name": "lossy", "protocol": "folder", "folder": os.path.join(a.tmp, "lossy")}))
    key = "m-a00000000001"

    def restart():
        a.loop.run_until_complete(a.state.archive._save_missed())
        fresh = am.ArchiveManager(a.state)
        a.loop.run_until_complete(fresh._in("check", fresh._load))
        a.state.archive = fresh
        return fresh

    def warning():
        st, page, _ = ui(a, admin, "GET", "/settings/archive")
        row = page.split(f'data-archive-row="{d.id}"', 1)[1].split("</tr>", 1)[0]
        return row.split("data-archive-missed>", 1)[1].split("<form", 1)[0].strip() \
            if "data-archive-missed" in row else ""

    a.state.archive._count_missed(d, key, 1, 5)
    a.state.archive._dropped_said[(d.id, key)] = {"notified_at": am._mono()}
    a.state.archive._missed_changed = True
    restart()
    assert "5 records were dropped" in warning(), "kept over a restart"
    # no token acknowledges (an admin's neither), nor an operator, nor a form without CSRF
    st, doc, _ = api(a, "POST", f"/api/v1/history/archive/{d.id}/acknowledge", TOKENS["admin"])
    assert st == 403, (st, doc)
    st, _p, _ = ui(a, sessions["op"], "POST", "/settings/archive/acknowledge",
                   fields={"_csrf": CSRF, "id": d.id, "missed": "5"})
    assert st == 403, st
    st, _p, _ = ui(a, admin, "POST", "/settings/archive/acknowledge",
                   fields={"_csrf": "wrong", "id": d.id, "missed": "5"})
    assert st == 403 and "5 records" in warning(), st
    # the form acknowledges up to what it showed: a drop counted since stays
    a.state.archive._count_missed(d, key, 6, 7)
    st, _p, _ = ui(a, admin, "POST", "/settings/archive/acknowledge",
                   fields={"_csrf": CSRF, "id": d.id, "missed": "5"})
    assert st == 303 and "2 records were dropped" in warning(), warning()
    assert not [k for k in a.state.archive._dropped_said if k[0] == d.id], "said again at once"
    assert "lossy: 5 records dropped before they were sent acknowledged" in audit_text(a)
    # the page's call (JSON), then a restart: the warning stays gone, the count stays
    st, doc, _ = ui(a, admin, "POST", f"/api/history/archive/{d.id}/acknowledge", {})
    assert st == 200 and doc["acknowledged"] == 2, (st, doc)
    assert doc["status"]["missed"] == 7 and doc["status"]["missed_acknowledged"] == 7, doc
    st, doc, _ = ui(a, admin, "POST", f"/api/history/archive/{d.id}/acknowledge",
                    {"missed": "x"})
    assert st == 400, (st, doc)
    # a garbled count in the form is refused as the call refuses it (never "all")
    a.state.archive._count_missed(d, key, 8, 8)
    for bad in ("x", "²", "-1", "1e3"):
        st, _p, _ = ui(a, admin, "POST", "/settings/archive/acknowledge",
                       fields={"_csrf": CSRF, "id": d.id, "missed": bad})
        assert st == 400 and "1 record was dropped" in warning(), (bad, st)
    # deleted while the call ran: 404 (the form: no such destination)
    real_ack = a.state.archive.acknowledge_missed

    async def gone(*_a, **_kw):
        raise KeyError(d.id)

    a.state.archive.acknowledge_missed = gone
    try:
        st, doc, _ = ui(a, admin, "POST", f"/api/history/archive/{d.id}/acknowledge", {})
        assert st == 404 and doc["error"] == "not_found", (st, doc)
        st, _p, _ = ui(a, admin, "POST", "/settings/archive/acknowledge",
                       fields={"_csrf": CSRF, "id": d.id, "missed": "8"})
        assert st == 303, st
    finally:
        a.state.archive.acknowledge_missed = real_ack
    st, doc, _ = ui(a, admin, "POST", f"/api/history/archive/{d.id}/acknowledge", {})
    assert st == 200 and doc["acknowledged"] == 1, doc
    restart()
    assert warning() == "", "acknowledged: gone, also after a restart"
    st, doc, _ = api(a, "GET", f"/api/v1/history/archive/{d.id}", TOKENS["admin"])
    assert doc["status"]["missed"] == 8 and doc["status"]["missed_acknowledged"] == 8, doc
    st, text, _ = api(a, "GET", "/api/v1/metrics", TOKENS["admin"])
    assert any(line.startswith("ser2net_archive_missed_records_total") and 'name="lossy"' in line
               and line.endswith(" 8") for line in text.splitlines()), "the metric keeps them"
    # a new drop: the warning again, its number only
    a.state.archive._count_missed(d, key, 9, 11)
    assert "3 records were dropped" in warning(), warning()
    a.loop.run_until_complete(a.state.archive.delete_destination(d.id))
    print("records dropped before they were sent: the warning stays over a restart until an "
          "admin acknowledges it (form or call; no token, CSRF, audited), the count stays, a "
          "new drop warns again  OK")


def test_restore_keeps_archive(a, sessions):
    """T13: restoring a local backup with "history" ticked never brings back the archive
    destinations or takes the backup passphrase away: an old SFTP host key with the stored
    password, a deleted destination with its credentials."""
    arch = a.state.archive
    k1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    k2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOj7FVwPMpb6tp75jpnj/BKB/7bpLjggbdG1TGT6CXoj"
    d = a.loop.run_until_complete(arch.save_destination({
        "name": "restore-nas", "protocol": "sftp", "host": "127.0.0.1", "port": 2222,
        "username": "archive", "credentials": {"password": SECRET}, "host_key": k1},
        user="admin"))
    a.loop.run_until_complete(arch.save_destination(
        {"host_key": k2, "credentials": {"password": SECRET}}, d.id))
    target = None
    for name in a.state.store.backup_names():
        doc = json.loads(a.state.store.read_backup(name))
        dd = ((doc.get("history") or {}).get("archive") or {}).get("destinations") or []
        if any(x.get("host_key") == k1 for x in dd):
            target = name
    assert target, a.state.store.backup_names()
    secret_before = dict(a.state.config.history.archive.backup_secret or {})
    st, _page, _ = ui(a, sessions["admin"], "POST", "/settings/backups/restore",
                      fields={"_csrf": CSRF, "name": target, "history": "1"})
    assert st in (200, 303), st
    now = a.state.config.history.archive.get(d.id)
    assert now is not None and now.host_key == k2, "the old host key never comes back"
    assert dict(a.state.config.history.archive.backup_secret or {}) == secret_before
    a.loop.run_until_complete(arch.delete_destination(d.id))
    print("a restore with the traffic-history settings keeps the archive destinations and "
          "the backup passphrase as they are  OK")


def test_reason_in_page_language(a, sessions):
    """(#294) The SSH host key reasons in the page's language: each of them (also inside a
    longer status, with the key type it names), on the archive page, in the summary of
    Settings → Traffic history and in Test connection's answer to the page; the REST API
    keeps the English."""
    from ser2netweb import i18n

    gone = P.TYPE_GONE.format("ecdsa-sha2-nistp256")
    fp = "SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU"
    reasons = {P.NO_HOST_KEY_TYPE: TR[P.NO_HOST_KEY_TYPE],
               P.NO_COMMON_HOST_KEY: TR[P.NO_COMMON_HOST_KEY],
               P.RSA_PIN_REFUSED.format(fp): TR[P.RSA_PIN_REFUSED].format(fp),
               gone: TR[P.TYPE_GONE].format("ecdsa-sha2-nistp256")}
    for english, turkish in reasons.items():
        assert turkish != english, english
        for lang, want in (("en", english), ("tr", turkish)):
            token = i18n.set_language(lang)
            try:
                got = aroutes.shown_reason(f"line m-x: {english} (try 2)")
            finally:
                i18n.reset(token)
            assert got == f"line m-x: {want} (try 2)", (lang, got)
    assert aroutes.shown_reason("the SSH connection failed (KeyExchangeFailed 3)") == \
        "the SSH connection failed (KeyExchangeFailed 3)", "the others as they are"
    assert aroutes.shown_reason(None) is None and aroutes.shown_reason(3) == 3, "no text"

    arch = a.state.archive
    d = a.loop.run_until_complete(arch.save_destination(
        {"name": "old box", "protocol": "folder", "folder": os.path.join(a.tmp, "old-box")}))
    turkish = reasons[P.NO_HOST_KEY_TYPE]
    arch._st(d.id).update(state="failing", error=P.NO_HOST_KEY_TYPE, failures=3)
    tr_admin = sessions["admin"] + "; ser2net_lang=tr"
    for cookie, want in ((sessions["admin"], P.NO_HOST_KEY_TYPE), (tr_admin, turkish)):
        st, page, _ = ui(a, cookie, "GET", "/settings/archive")
        row = page.split(f'data-archive-row="{d.id}"', 1)[1].split("</tr>", 1)[0]
        assert st == 200 and f"⚠ {want}" in row, row
        st, page, _ = ui(a, cookie, "GET", "/settings")
        item = page.split(f"/settings/archive/{d.id}", 1)[1].split("</li>", 1)[0]
        assert st == 200 and f"⚠ {want}" in item, item
    st, doc, _ = api(a, "GET", f"/api/v1/history/archive/{d.id}", TOKENS["admin"])
    assert st == 200 and doc["status"]["error"] == P.NO_HOST_KEY_TYPE, (st, doc)
    # Test connection: the page's call gets the page's language
    real = arch.test

    async def fails(_dest):
        return {"ok": False, "detail": gone}

    arch.test, limit = fails, aroutes.TESTS_PER_MINUTE
    aroutes.TESTS_PER_MINUTE = 100   # (the tests above had the admin's 6 a minute)
    try:
        st, doc, _ = ui(a, tr_admin, "POST", f"/api/history/archive/{d.id}/test")
        assert st == 200 and doc == {"ok": False, "detail": reasons[gone]}, (st, doc)
        st, doc, _ = ui(a, sessions["admin"], "POST", f"/api/history/archive/{d.id}/test")
        assert doc["detail"] == gone, doc
    finally:
        arch.test, aroutes.TESTS_PER_MINUTE = real, limit
    arch._st(d.id).update(state="idle", error="", failures=0)
    a.loop.run_until_complete(arch.delete_destination(d.id))
    print("the SSH host key reasons: in the page's language on the archive page, in Settings' "
          "summary and in Test connection's answer, English in the REST API  OK")


def test_settings_summary(a, sessions):
    """Settings' summary of a destination: some lines failed, or history about to be dropped
    before it was sent, are warnings there too; the last upload is green only without them."""
    arch = a.state.archive
    d = a.loop.run_until_complete(arch.save_destination(
        {"name": "half box", "protocol": "folder", "folder": os.path.join(a.tmp, "half-box")}))
    real = arch.status

    def item(**status):
        arch.status = lambda did: dict(real(did), **status) if did == d.id else real(did)
        try:
            st, page, _ = ui(a, sessions["admin"], "GET", "/settings")
        finally:
            arch.status = real
        assert st == 200, st
        return page.split(f"/settings/archive/{d.id}", 1)[1].split("</li>", 1)[0]

    now = time.time()
    out = item(state="partial", last_ok=now)
    assert "⚠ some lines failed" in out and "last upload" in out and "tag-ok" not in out, out
    out = item(state="ok", last_ok=now, behind=["m-a00000000001"])
    assert "not got yet: m-a00000000001" in out and "tag-ok" not in out, out
    out = item(state="failing", error="disk full", last_ok=now, behind=["m-a00000000001"])
    assert "⚠ disk full" in out and "not got yet: m-a00000000001" in out, out
    out = item(state="ok", last_ok=now, behind=[])
    assert "tag-ok" in out and "⚠" not in out, out
    a.loop.run_until_complete(arch.delete_destination(d.id))
    print("Settings' summary warns of failed lines and of history about to be dropped  OK")


def test_session_kinds(a, sessions):
    """The session search's Kind list offers every CAN service's kind and the ones recorded
    for the pcap downloads, the adapter tools and the signals."""
    from ser2netweb.can.services import cannelloni, pcap, slcan, socketcand
    st, page, _ = ui(a, sessions["admin"], "GET", "/history")
    kinds = page.split('<select name="kind">', 1)[1].split("</select>", 1)[0]
    offered = set(re.findall(r'<option value="([^"]+)"', kinds))
    want = {"signals", "tool", "job", pcap.PcapService.name, slcan.SlcanService.name,
            cannelloni.CannelloniService.name, socketcand.SocketcandService.name}
    assert st == 200 and want <= offered, sorted(want - offered)
    print("the session search offers every recorded kind of a CAN session  OK")


if __name__ == "__main__":
    with App(config()) as a:
        sessions = {u: sign_in(a, u) for u in ("admin", "op", "view")}
        test_access(a, sessions)
        test_secrets_and_changes(a, sessions)
        test_forms(a, sessions)
        test_api_docs_metrics_events(a)
        test_missed_acknowledged(a, sessions)
        test_restore_keeps_archive(a, sessions)
        test_reason_in_page_language(a, sessions)
        test_settings_summary(a, sessions)
        test_session_kinds(a, sessions)
    print("\nPASS: the archive destinations in the web layer")
